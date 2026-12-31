# 16　计划、上下文与会话记忆

[项目入口](../../README.md) · [运行与评价](../14-Harness运行与评价/README.md) · [现行协议](../12-智能体接口与协作协议/README.md)

本章讲 `find` 对照流程。每轮先组装 Context，管家可直接委派或读取和修改计划。Harness 校验并派发首步，收到工具原件后再更新记忆。四角色统一循环、用户审批和运行恢复见[第 17 章](../17-统一工作循环与权限/README.md)。

## 管家如何调用 Planning

1. **组装上下文**　检查会话和截止时间后，宿主读取当前目标、可见进度、上轮反馈、剩余预算与条件版本。未决房源带有已核实的通勤时长、暂算金额和合同状态。系统没有预先列出候选任务。
2. **按需读计划**　离线对照策略仍使用 `read_plan`。模型可在没有计划时直接用 `delegate_task` 派发一步，无需预读或提交计划。已有计划时会提供当前版本和待执行步骤，直接委派不推进计划版本。
3. **管家决定**　选择 `submit_plan` 首次创建，`update_plan` 替换全部未执行步骤，或 `continue_plan` 继续原计划。每次写入都要带上读到的修订号。管家指定角色、动作、房号、顺序与具体目标。
4. **宿主校验**　检查会话、条件和记忆版本、计划修订号、任务数量、角色权限、房号、证据依赖、时间和调用额度。校验整份提案，只有首步能进入本轮执行。每次继续都要再次验证其余步骤。
5. **观察并重排**　提交成功后计划修订号加一。宿主将管家指定的目标送给业务角色，自己绑定参数和证据。错误指令退回标准错误码，模型有一次修正机会。上下文过期或额度耗尽时立即停止。

以下是首次搜索结束后，管家自行提交两步调查的一种可能。示例中的房号必须已出现在本轮 `progress` 中。

~~~json
{
  "tool": "update_plan",
  "revision": 1,
  "steps": [
    {"action": "estimate", "role": "Analyst", "ids": ["H03"], "goal": "先估算通勤和月总开支"},
    {"action": "audit", "role": "Auditor", "ids": ["H01"], "goal": "核实付款方式"}
  ]
}
~~~

第一步返回后，管家可以用 `{"tool":"continue_plan","revision":2}` 核查 H01，也可以用 `update_plan` 把下一步改为优先核查 H03。已产生的证据和已执行记录都会保留。这里的 `audit` 只发起租约核查，不赋予管家修改独立审核规则的能力。

| 角色 | 可制定的动作 | 适用条件 |
|---|---|---|
| Scout | search | 搜索范围未穷尽，`ids` 传空列表。宿主绑定授权来源、区域和分页 |
| Analyst | estimate | 合同未查，且还没有可复用的通勤记录 |
| Auditor | audit | 指定房源尚未完成租约核查 |
| Analyst | price | 租约已核验，需查询通勤并核费 |
| Analyst | revise、confirm_cost | 有可复用通勤记录，分别适用于存在新增收费、无新增收费的核费任务 |

## 一次运行，三种查看方式

~~~powershell
$log = "rental-usage-$([guid]::NewGuid().ToString('N')).jsonl"
$report = python -X utf8 -m rental find --usage-log $log --json | ConvertFrom-Json
$report.plan
$report.trace | Select-Object step, action, plan_tool, plan_revision, pending_actions, depends_on
$report.usage_log | Where-Object { $_.event -eq 'reuse_commute' }
~~~

- `plan` 显示目标、合格房号、缺口和管家留下的 `pending` 步骤。空队列也可能意味着还未规划。会话是否成功要看 `status` 和 `reason`。
- `trace` 保留已执行步骤。用 `coordinator_task_id` 关联管家决策，`task_id` 关联业务派发。`depends_on` 列出输入证据的来源任务，`pending_actions` 列出当时尚待执行的动作。
- `usage_log` 默认随报告返回。指定 `--usage-log` 时，每个事件立即写入一行 UTF-8 JSON。文件所在目录须已存在，已有文件会被拒绝，以免覆盖其他运行。文件名匹配 `rental-usage*.jsonl` 时 Git 会忽略它。使用 `--db runs.sqlite3` 还可随报告归档，回放沿用[第 14 章](../14-Harness运行与评价/README.md)的命令。

## 单步看计划如何改变

~~~python
from rental.application import create_harness

h = create_harness()
print(h.next_plan().snapshot()["pending"])  # 初始时没有计划
for _ in range(4):
    h.step()
    print(h.trace[-1]["plan_tool"], h.next_plan().snapshot()["pending"])
report = h.run()
step = next(s for s in report["trace"] if s["action"] == "revise")
print(step["tools"], step["depends_on"])
print([e for e in report["usage_log"] if e.get("task_id") == step["task_id"]])
~~~

默认样例中第三步发现 H03 的额外费用。第四步只调用 `calculate_cost`，月总从 3112 元更正为 3464 元。若 Analyst 提前交付了带有效通勤原件的部分结果，宿主会保留票价，费用仍未知。合同核验完成后可据此核费。没有有效结果的失败回复不能当作已核实事实。

## 到哪里改代码

| 入口 | 负责的行为 |
|---|---|
| [engine.py](../../rental/orchestration/engine.py) | `step()` 和 `run()` 共用执行循环，管理预算、轮询、停止与报告 |
| [coordinator.py](../../rental/agents/coordinator.py) | 管家调用计划工具。模型模式自行输出结构化指令，离线模式用可复现的规则起草计划 |
| [planning.py](../../rental/orchestration/planning.py) | `PlanningTurn` 绑定一轮的控制工具。`Planning.commit()` 在校验回复后更新剩余步骤并签发首步 |
| [context.py](../../rental/orchestration/context.py) | 按角色选取约束，给管家装入调查进度，按房号、检查项和引用裁剪业务输入。返回独立副本 |
| [memory.py](../../rental/orchestration/memory.py) | `SessionMemory` 持有候选、通勤、审核、账单与证据原件。工具观察与核验后的业务结果分开管理，导出精简证据索引 |
| [dispatch.py](../../rental/orchestration/dispatch.py) | 创建 v1.0 消息、绑定工具、检查归属与时限、核对原件并提交业务结果 |
| [usage.py](../../rental/orchestration/usage.py) | `UsageLog` 生成有序事件，提供快照及可选的 JSONL 导出 |

### 计划与记忆的有效期

- `version` 表示租客条件版本。调用 `h.tighten_commute(30)` 后重新筛选房源，保留仍适用的原始通勤记录。
- `revision` 表示已接受的计划操作次数。`memory_revision` 表示已提交的业务结果批次。条件变化后旧计划的剩余步骤失效。新证据到达后，管家可以重新确认剩余步骤。读取快照和报告不消耗预算。
- 原始工具记录按引用保存。通勤复用需核对房号、目的地、数据源版本、观察时间、通勤时段、往返口径和原件。历史账单保留独立编号，重审后必须重新核费。
- 会话结束后可通过 SQLite 查归档报告。工作记忆限当前进程和当前会话，尚不支持重启续跑和跨会话检索。

### 各角色可见范围

| 角色 | 输入范围 |
|---|---|
| Coordinator | 住房、预算、工作、偏好、上轮反馈、未决房源的状态摘要与剩余额度 |
| Scout | 住房、预算、搜索范围与已查房号。候选由搜索工具返回 |
| Analyst | 与任务相关的工作、预算、作息和配套条件，按本轮房号与证据引用取通勤和费用索引 |
| Auditor | 住房条件、待核房号、对应租约与对话索引、允许核对的主张编号。原文仍需调用工具 |

业务角色继续使用各自的常驻指令。计划工具仅通过本地控制接口绑定到本轮管家，模型经 JSON 指令调用。模型客户端原来的 `index` 选择协议已停用。业务派发沿用 v1.0 的 `DELEGATE` 与 `REPLAN`。未修改业务工具白名单或数据库表。动态增授、独立监督事件和审批恢复属于后续工作。

## 日志怎么读

每个事件都有 `session_id`、`seq`、`elapsed_ms`、`version`、`module` 和 `event`。时间为从本会话日志初始化开始的累计毫秒。按需记录任务编号、角色、动作、状态和整数统计。原始提示、模型回复、房源正文、联系方式和服务密钥不写入模块日志。

| 模块 | 常用事件 | 排查方法 |
|---|---|---|
| planning | read_plan、submit_plan、update_plan、continue_plan | 查看管家读取的修订号、提案类型和步骤数 |
| planning | committed、rejected、result、idle、constraints_changed、stopped | 查看接受的首步、替换和保留的步骤数、拒绝码、业务结果及最终状态 |
| context | built | 用任务号查看输入字段数、条件数、证据引用数、剩余调用次数 |
| memory | candidates、reviews、reuse_commute、assessments | 区分新增候选、审核结果、复用的通勤数量与本轮核费数量 |

### 本次离线验证记录

默认案例产生 59 条使用日志，其中 planning 33 条、context 16 条、memory 10 条。第一轮日志依次为管家 `context.built`、`planning.read_plan`、`planning.submit_plan`、`planning.committed`、Scout 的 `context.built`、`memory.candidates`、`planning.result`。共派发 8 次，调用业务工具 50 次，推荐 H07 和 H05。

另一次四轮模拟使用脚本模型。第三轮尝试调查尚未查到的 H08，日志第 18 条为 `LISTING_SCOPE`。第 20 条记录修正后的计划通过，`replaced=1`，原计划中尚未执行的 H01 核查被 H03 核查替换。未对 H08 执行调查。此样例只验证改计划和纠偏。

~~~powershell
python -X utf8 -B -m unittest discover -s tests -p test_orchestration.py -v
python -X utf8 -B -m unittest discover -s tests -p test_planning_tools.py -v
python -X utf8 -B -m unittest discover -s tests -p test_usage_log.py -v
python -X utf8 -B -m unittest discover -s tests -q
python -X utf8 -B -m evaluation.harness
python -X utf8 -B -m evaluation.compare
~~~

[计划工具测试](../../tests/test_planning_tools.py)覆盖自定目标、分批派发、替换未执行步骤、拒绝错误提案和修正。[模块测试](../../tests/test_orchestration.py)覆盖调用顺序、跨会话隔离、部分通勤结果复用和上下文裁剪。[日志测试](../../tests/test_usage_log.py)覆盖失败收束、文件保护、JSONL 输出和 SQLite 回放一致性。全部使用本地测试数据，未请求真实模型。
