# 找房 Harness 的运行与评价

[返回总览](../README.md) · [业务交接](../13-开发者A业务模块交接说明/README.md) · [通信协议](../12-智能体接口与协作协议/05-通信协议/README.md)

## 五分钟复现

在仓库根目录按[运行说明](../../README.md)安装依赖。下文的 python 使用已装依赖的解释器。

~~~powershell
python -X utf8 -m rental find
python -X utf8 -m rental find "帮我找两套中关村附近的房子，每月总支出不能超过 3200 元。"
python -X utf8 -m rental find --contract first
python -X utf8 -m rental find --contract late
python -X utf8 -m rental find --raw
python -X utf8 -m rental find --max-tools 2
python -X utf8 -m rental find --strategy round_robin --all
~~~

首版用中文模板抽取中关村或望京、月总、签约上限、通勤和套数。明确给出地点和月总后，其他项默认签约 1 万元、通勤 45 分钟、两套。教学住房为 2027 年 2 月 1 日入住的一居整租、有独卫、偏好厨房和电梯，每月通勤 22 天。含糊预算、冲突和未支持的硬条件需先澄清。当前只能用样例中的工作日通勤汇总。

原始八套房缺地点编号，默认在内存副本上补 SIM 标识，不产生坐标。加 --raw 保留原样，本轮应报告缺失并停下。房源、合同、交通均为模拟。不会联系房东、提交预约或发起交易。

## 怎么看懂一次执行

1. [应用入口](../../rental/application.py) 建立独立会话、教学时钟和预算。每个会话默认最多 20 轮、60 次业务工具和 240 秒。
2. [执行循环](../../rental/orchestration/engine.py) 依据候选、租约审核、账单和缺项列出可行动作。[管家](../../rental/agents/coordinator.py) 决定先做哪一项。自动模式允许首批先估价，发现强制收费后优先核验后续房源的合同。first 和 late 固定证据先后次序，便于做受控实验。
3. [派发器](../../rental/orchestration/dispatch.py) 经 run_checked 调用四个角色。每个业务步骤有两对 TASK 和 RESULT，第一对产生管家提案，第二对执行具体业务。只有宿主能登记证据和更新排序。重复提案、未知选项、跨房源证据、过期结果和超限调用均受检查。
4. 例如青禾公寓初算每月 3,112 元。租约第 7 条新增托管费 232 元和宽带费 120 元，原票价不变，单独重算得 3,464 元。原账单与更正账单按不同 cost_ref 保存。未通过核验的房源不进入推荐。首批合格数不够则排除已查房号补搜。
5. COMPLETE 代表达到了本次目标。PARTIAL 表示已尽力但存在证据缺口或合格数不足。BLOCKED 表示预算或校验等阻止继续执行。程序退出码分别为 0、0、1，输入错误为 2。默认达到数量即停，--all 查完授权范围后再择优。

### 单步调度、条件变化、纠偏

~~~python
from rental.application import create_harness

h = create_harness(exhaustive=True)
while h.status == "RUNNING":
    h.step()
    if h.trace and h.trace[-1]["action"] == "estimate":
        h.tighten_commute(30)
        break
report = h.run()
print(report["events"], report["recommendations"])
~~~

收紧通勤后，保留已核对的时长和票价，重新判断是否达标，后续任务使用新版本。只支持在轮次之间收紧通勤。要观察错误信息如何处理，在新会话的同一时刻将上面的条件变更替换为 `h.dispute_monthly("H03", 290000)`，金额单位为分。查看 disputes，未证实的说法先挂起，取得正式核费原件后再接受或驳回。

### 归档与追溯

~~~powershell
python -X utf8 -m rental find --db runs.sqlite3
python -X utf8 -m rental replay <会话号> --db runs.sqlite3 --json
~~~

第二条命令中的 <会话号> 请连同尖括号替换为上一条输出的会话号。报告包含 trace、events、disputes、ranking、evidence_index 和成本统计。由 ranking 的 evidence_refs 反查来源工具和任务编号，由 trace 的 changes 关联新旧账单。只存可核对的结果和字段，不保存密钥、原始聊天或整个模型上下文。回放只读取已完成报告，不会重新执行。尚未实现进程中断后的续跑。

### 可选真实模型

默认使用[离线客户端](../../rental/adapters/offline.py)和规则管家。显式设置 RENTAL_MODEL_URL（完整的 HTTPS /chat/completions 地址，本机允许 HTTP）、RENTAL_MODEL_NAME 和 RENTAL_MODEL_KEY 后运行 `python -X utf8 -m rental find --live`。密钥只放运行环境。运行时将发送约束、模拟业务数据和工具上下文给配置的服务，可能产生费用。供应商须支持非流式响应、模型版本及输入输出 token 统计。若配置不完整会拒绝启动，调用异常会挂起，不自动切回离线模式。业务模型提出工具或结论，模型管家从已授权选项中选择。同步网络请求的总耗时还受底层网络调用影响。

## 怎样判定 Harness 做得好

任务书第 4–7 页要求独立任务、动态调度、证据与纠偏、量化对照。以下为离线验收基线。最终仍要保留各角色独立运行产物并补充实际模型运行记录。

~~~powershell
python -X utf8 -m unittest discover -s tests -v
python -X utf8 -m evaluation.harness
python -X utf8 -m evaluation.compare
python -X utf8 -m evaluation.compare --json
~~~

- **任务达标。** 先看状态、顺序和硬条件。只有一套符合客户新要求时，明确只给一套也算通过。通过率单列，不能用少调用几次抵消超预算、缺证据或越权。
- **证据完整。** 固定分母为八条通勤、H02 的租约风险及 H03、H05、H07、H08 的正式账单，收紧通勤时只要求 H07 的正式账单。测量能匹配同一会话、房号、来源和数值的项数。只覆盖这些预设判断。
- **能纠偏。** 在第一次暂算后注入无依据的 2,900 元月总，检查它是否进入待核、是否关联正式账单被驳回、有无污染最终结果。没有注入的案例标为不适用。
- **能改计划。** 同一时刻将通勤上限从 45 分钟改到 30 分钟。检查版本变化、后续派发范围、已查通勤是否复用及最终合格名单。
- **成本可比。** 同一份样例、角色、工具权限、预算与查全模式。轮询按 Scout → Analyst → Auditor 循环，当前角色无工作时记录空转并扣一个轮次，不调用模型。两组都使用规则或模拟回复，模型请求和实际 token 均为零。工具统计为派发角色的实际调用，不计宿主确定性排名。

### 本次离线对照

[配对评测](../../evaluation/compare.py)每个组合各运行一次。两种策略均通过三个案例。数字顺序为动态调度 / 固定轮询。

| 同一输入与干预 | 预期和实测结果 | 证据覆盖（两组各自） | 业务派发 | 空转 | 工具 |
| --- | --- | --- | --- | --- | --- |
| 正常筛选 | 推荐松风里、梧桐院 | 13/13 | 8 / 9 | 0 / 5 | 50 / 53 |
| 中途收紧通勤 | 只推荐松风里，说明未满两套 | 10/10 | 7 / 7 | 0 / 1 | 41 / 41 |
| 插入错误月总 | 驳回错误说法，青禾公寓不入选 | 13/13 | 8 / 9 | 0 / 5 | 50 / 53 |

结论限于这三道教学题。动态调度共少 6 次工具调用和 11 个空轮，未观察到正确率差异。空轮没有实际模型调用，不能据此推算节省的 token。扩展到真实模型时应锁定版本、提示词和输入，在未见案例上重复多轮，分别报告通过率、失败原因、输入输出 token、耗时中位数及第 95 百分位。

[另八项验收](../../evaluation/harness.py)覆盖合同时序、工具额度、缺失地点等。望京样例最能说明质量与成本的取舍。首批够用即停使用 32 次工具，选 H01、H05。查完整体使用 50 次，选 H06、H01。两种策略都满足硬条件，前者漏掉全量排名第一的房源。

## 审查边界

- PR #2 在后续轮次展示的工具余额与实际剩余额度有偏差，PR #3 已同步两处数值。
- PR #3 的教学合同解析器可能漏掉与自愿项目混写的强制费用。宿主将含可选或减免用语的材料保守地列为待核，不当作无附加费。原解析器仍不能处理任意真实合同。
- 排名输入可能同时缺少费用分项和对应合计。宿主核对费用工具原件、审核和票价，禁止只依赖展示账单。分段路网尚未开放给本入口，当前只使用工作地一致的教学汇总票价。
- 相关回归见[证据测试](../../tests/test_dispatch_evidence.py)及[调度测试](../../tests/test_harness.py)。本版本不声称已验证线上模型、跨进程并发、任意合同或真实预约。
