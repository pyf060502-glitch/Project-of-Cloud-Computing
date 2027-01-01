# Project-of-Cloud-Computing

大学生租房多智能体系统 · 云计算课程项目

[代码文件树与每个文件的用途](#代码文件树) · [四个角色如何协作](docs/17-统一工作循环与权限/README.md) · [完整设计文档](docs/README.md)

命令行可以在八套教学房源中完成检索、核验、费用纠偏、补搜和排序。默认使用离线模型替身，可选接入模型服务。地图、预约和网页尚未接入运行流程。开发前先读 [AGENTS.md](AGENTS.md)，A 使用 `dev-a`，B 使用 `dev-b`。

## 本地运行

在仓库根目录使用 PowerShell 运行。建议 Python 3.11 或 3.12。首次创建环境并安装依赖，后续命令可离线执行。

~~~powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 -m rental
.\.venv\Scripts\python.exe -X utf8 -m rental work
.\.venv\Scripts\python.exe -X utf8 -m rental find
.\.venv\Scripts\python.exe -X utf8 -m rental find "我在望京上班，月总预算3200元，签约最多15000元，通勤最多45分钟，找两套" --all
.\.venv\Scripts\python.exe -X utf8 -m evaluation.harness
.\.venv\Scripts\python.exe -X utf8 -m evaluation.compare
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
~~~

## 先看一次请求走过哪些代码

**用户入口是 `work`。** 应用把第一句话原样投递到管家的收件箱。管家可以先追问、查资料、委派或建计划，也可以按需使用 `parse_query`。没有给出的条件保持未知。

~~~powershell
python -X utf8 -m rental work "我准备去北京实习，想找一个住得舒服一点的地方，平时可能经常加班，帮我看看。"
~~~

离线管家会先确认上班区域和月总预算。命令行会给出带会话号和问题号的回复命令，把其中的“你的补充”替换成自己的回答。会话默认保存在当前目录的 `work.sqlite3`，包括用户原话。详见[多轮问答与恢复示例](docs/17-统一工作循环与权限/README.md#用户原话怎样交给管家)。

不带原话运行 `python -X utf8 -m rental work` 使用明确标注的完整教学示例。四个角色共用一套工作循环。管家和 Auditor 平级，宿主独立派发审查任务。只查一套可加 `--focus H07`，此时离线管家跳过建计划。

| 想弄清的问题 | 从哪里开始读 |
| --- | --- |
| 网页或命令行将来怎样启动、恢复任务？ | [application.py](rental/application.py) 的 `create_workflow` 创建会话，命令行从 [__main__.py](rental/__main__.py) 调用 |
| 谁理解用户原话，谁核对条件？ | [workflow.py](rental/orchestration/workflow.py) 投递消息。管家决定是否调用解析工具，[intake.py](rental/orchestration/intake.py) 核对每项条件的消息来源，合并补充内容。[回归测试](tests/test_intake.py) 包含不调用解析工具完成找房的例子 |
| 谁在什么时候作决定？ | [agent_loop.py](rental/orchestration/agent_loop.py) 选择有消息的角色。[work_policy.py](rental/orchestration/work_policy.py) 存放常驻指令和离线决策策略 |
| 模型能看到什么、能调用什么？ | [workflow.py](rental/orchestration/workflow.py) 的 `_context` 按授权准备输入，`_execute` 在调用前重新检查。[capabilities.py](rental/orchestration/capabilities.py) 定义允许提交的参数 |
| 谁能给权限，谁能拦住错误推荐？ | [permissions.py](rental/orchestration/permissions.py) 管任务授权与用户决定。[review.py](rental/orchestration/review.py) 记录独立审核与补证。[工作流测试](tests/test_workflow.py) 展示具体情形 |
| 怎样验证计算结果？ | [work_tools.py](rental/orchestration/work_tools.py) 调用已有的业务适配器，[dispatch.py](rental/orchestration/dispatch.py) 核对原件，[ranking.py](rental/ranking.py) 按硬条件筛选和排序 |

运行 `python -X utf8 -m rental work --focus H03 --withhold-cost --db work.sqlite3` 可看到通勤已查、核费待授权。如何用同一张审批卡同意或拒绝，见[审批与重启示例](docs/17-统一工作循环与权限/README.md)。测试数据和 SQLite 会话只供本地演示。

保留 `find` 作为历史调度对照。它仍会预先按固定格式解析并使用教学设定。可观察哪条合同改变了月总费用，再比较 `--contract first` 和 `--contract late`。详见[最小 Harness 运行与评价](docs/14-Harness运行与评价/README.md)，含可选模型配置、SQLite 报告回放、条件变化与固定轮询对照。

调试调度过程时，运行 `python -X utf8 -m rental find --usage-log rental-usage.jsonl`。每次使用新文件名。查看下一步任务、上下文范围、证据复用和日志字段，请读[计划、上下文与会话记忆](docs/16-计划上下文与记忆/README.md)。

## 目录与开发约定

| 路径 | 用途 |
| --- | --- |
| rental/__main__.py、rental/application.py | 数据检查、中文找房、回放入口和教学会话组装 |
| rental/schemas.py | Pydantic 2 公共模型，运行时读取 docs/12 下的消息和工具 Schema，部署时须一并保留 |
| rental/agents/、rental/tools/ | 四个角色、业务角色执行循环及证据工具 |
| rental/orchestration/ | `work` 用工作循环接入任务授权、独立审核和恢复。`find` 用原调度器对比计划策略。两者复用业务证据校验 |
| rental/store/、evaluation/ | 运行报告归档、独立验收与调度对照 |
| rental/adapters/demo.py | 读取 docs 下的原始 CSV 和 JSON，检查房源、条款及时段关联。CSV 字段保留字符串 |
| tests/ | 样例读取与角色协议一致性测试 |
| docs/ | [设计总览](docs/README.md)、原始样例、通信协议及交互原型 |

后续按[架构规划](docs/02-系统架构与接口/README.md)逐步接入预约与页面。

## A 与 B 如何联调

双方共用 `rental.schemas` 和 `rental.agents.run_checked`。宿主组织消息，角色只拿到任务正文和经授权的上下文。以下为调用约定，完整离线示例见 [契约测试](tests/test_contracts.py)。

~~~python
from rental.agents import run_checked
from rental.schemas import Message

task = Message.model_validate(task_envelope)  # B 构造 TASK 信封
result = run_checked(agent, task, context, handlers)
payload = result.model_dump(mode="json")     # 宿主填入 RESULT 信封
reply = Message.model_validate({**reply_header, "payload": payload})
reply.check_reply(task)                      # 入库前检查回复归属
~~~

- 角色实现 `run(task: Task, context: Record, tools: Tools) -> Result`。传输需求时用 `constraints.model_dump(mode="json", exclude_unset=True)` 区分缺省和显式不限。费用统一整数分。
- 宿主提供按名称索引的 `ToolCall -> ToolResponse` 函数。角色只传业务参数，如 `tools["calculate_cost"](args)`。入口按角色筛选并校验参数与响应编号。各工具仍须校验自身 data，宿主仍须检查实时授权、预算、证据和数据库版本。
- [协议联调校验](docs/12-智能体接口与协作协议/06-联调样例/README.md)独立于单元测试，依赖已包含在 requirements.txt。

## 代码文件树

想跟踪一个租房请求，先看[命令行入口](rental/__main__.py)和[应用组装](rental/application.py)。再从 [workflow.py](rental/orchestration/workflow.py) 看四个角色如何协作，从 [agent_loop.py](rental/orchestration/agent_loop.py) 看每轮怎样推进。查一次工具调用是否获准时，先读 [permissions.py](rental/orchestration/permissions.py)，再读 [review.py](rental/orchestration/review.py) 看谁审核、何时需要补证。

**每次改动代码都同步文件树。** 先核对下方的用途说明。职责变化时修改[生成脚本](scripts/update_readme_tree.py)的 `NOTES`。新增 Python 文件可直接在模块文档字符串首行写一句中文说明。新增目录和其他源文件需在 `NOTES` 补充说明。随后从仓库根目录运行以下命令，并将 README 与代码一起提交。

~~~powershell
python -X utf8 -B scripts/update_readme_tree.py
python -X utf8 -B scripts/update_readme_tree.py --check
~~~

脚本只更新标记内的文件树。新增、改名或删除文件会改变目录结构，单改实现也会更新隐藏的内容摘要。单元测试会检查同步状态。测试和教学材料可在下方展开，完整设计章节见[文档索引](docs/README.md)。

<!-- code-tree:start -->

~~~text
./
├── .gitignore                 # 排除本机配置、缓存、数据库和运行日志
├── AGENTS.md                  # 两人协作分工、代码边界和交付检查
├── LICENSE                    # MIT 开源许可
├── README.md                  # 启动命令、联调约定和本文件树
├── requirements.txt           # Python 依赖和兼容版本范围
├── docs/                      # 协议、教学数据与可运行原型，详见下方折叠栏
├── evaluation/                # 离线评测和策略对照
│   ├── compare.py             # 在相同教学数据上对比策略结果和成本
│   └── harness.py             # 检查调度、费用纠偏、补搜和交付结果
├── rental/                    # 租房系统的命令行入口和业务实现
│   ├── __init__.py            # 声明 rental 包
│   ├── __main__.py            # 解析命令，调用找房、回放等入口
│   ├── application.py         # 将原话交给工作流或恢复会话，保留 find 对照入口
│   ├── ranking.py             # 先核对硬条件，再按偏好给合格房源排序
│   ├── requirements.py        # 提供管家可选的中文解析工具，find 对照流程先用它提取条件
│   ├── schemas.py             # 校验消息、任务、角色权限、工具参数及回执
│   ├── adapters/              # 接入教学数据、离线模型与可选的远程模型
│   │   ├── demo.py            # 校验房源、租约、通勤和预约样例，构建只读快照
│   │   ├── model_client.py    # 显式启用后向模型服务发请求，校验回复和超时
│   │   └── offline.py         # 离线模拟三个业务角色的模型回复
│   ├── agents/                # 四个角色的业务判断和模型调用约定
│   │   ├── __init__.py        # 提供统一角色入口，按协议筛选工具并校验调用
│   │   ├── analyst.py         # 核对通勤、配套和费用，汇总生活适配结果
│   │   ├── auditor.py         # 核查租约条款、强制费用、风险及补问草稿
│   │   ├── coordinator.py     # 管家选择直接委派或提交、调整调查计划
│   │   ├── model.py           # 定义模型请求、响应及可接受的决策格式
│   │   ├── runtime.py         # 单次业务派发中的模型调用、工具执行和结果校验
│   │   └── scout.py           # 选择搜索和补搜方式，用证据核准候选
│   ├── orchestration/         # 调度任务、执行授权、保存证据和独立复核
│   │   ├── agent_loop.py      # 四角色共用的消息循环、暂停恢复和独立审核预算
│   │   ├── capabilities.py    # 声明控制工具、角色能力范围和参数规则
│   │   ├── context.py         # 按角色和本轮任务裁剪条件与证据
│   │   ├── dispatch.py        # 创建任务，绑定业务工具，核对结果与原件
│   │   ├── engine.py          # 驱动找房基线的单步和自动调度，生成运行报告
│   │   ├── intake.py          # 核对条件的消息来源、合并用户补充、检查业务前置条件
│   │   ├── memory.py          # 保存候选、原件和已核实的通勤、租约、账单
│   │   ├── permissions.py     # 持久化任务授权、审批、额度、撤销和审计记录
│   │   ├── planning.py        # 校验计划版本和步骤，记录尚未执行的工作
│   │   ├── review.py          # 按事件级别触发审核，跟踪质疑和复核结论
│   │   ├── usage.py           # 记录模块事件、任务编号、耗时和调用计数
│   │   ├── work_policy.py     # 为消息循环提供角色指令和离线决策策略
│   │   ├── work_tools.py      # 在任务中调用并核验房源、路线、合同和费用工具
│   │   └── workflow.py        # 连接消息循环、任务授权、独立复核和进度恢复
│   ├── store/                 # 本地存储
│   │   └── runs.py            # 用 SQLite 归档和回放已生成的运行报告
│   └── tools/                 # 按授权查询数据和执行确定性计算
│       ├── analyst.py         # 为生活适配任务绑定交通和费用工具
│       ├── clauses.py         # 从条款和回复中核对必付费用及风险依据
│       ├── cost.py            # 核算月总开支与签约时应付金额
│       ├── listings.py        # 按条件检索、去重、核验在租状态和可补搜站点
│       └── transit.py         # 计算分时路线、换乘、沿途配套和票价
├── scripts/                   # 开发维护脚本
│   └── update_readme_tree.py  # 同步 README 的代码文件树，检查新增模块、用途和源码变更
└── tests/                     # 离线单元与集成测试，详见下方折叠栏
~~~

<details>
<summary>测试覆盖哪些行为</summary>

~~~text
tests/
├── mock_model_client.py       # 按脚本返回模型回复或模拟异常
├── repro_p0_01.py             # B 的独立修复验收
├── test_agent_loop.py         # 只用本地替身检验四个角色共用的队列、暂停、恢复与独立预算
├── test_agent_runtime.py      # 单次派发的工具批次、格式修复和预算
├── test_analyst.py            # 通勤、周边核验与费用复算
├── test_auditor.py            # 合同取证、阻断、草稿和费用交接
├── test_business_loop.py      # 三个业务角色的离线联合验收
├── test_business_safety.py    # A 提供的需求与收费验收向量
├── test_clauses.py            # 条款收费、否定语义和重复收费
├── test_contracts.py          # 角色消息、权限和工具绑定的兼容性
├── test_cost.py               # 月总、签约支出、舍入和减免
├── test_demo.py               # 教学快照完整性、票价和未知字段
├── test_dispatch_evidence.py  # 重算、排序和证据复用的边界
├── test_harness.py            # 找房调度、条件变化和停止规则
├── test_intake.py             # 验证管家接收用户原话、按需解析、追问合并与跨进程恢复
├── test_listings.py           # 硬条件过滤、缺失字段、翻页和去重
├── test_model_client.py       # 模拟模型服务的配置、请求和失败处理
├── test_offline_client.py     # 离线模型通过角色入口调用业务工具
├── test_orchestration.py      # 计划更新、上下文隔离和记忆复用
├── test_permissions.py        # 离线验证权限的委派、独立审核、用户确认和恢复边界
├── test_planning_tools.py     # 模型自拟任务、调整计划和错误修正
├── test_project.py            # 基础样例数量与四角色定义一致性
├── test_ranking.py            # 硬条件、软偏好和过期依据对排序的影响
├── test_readme_tree.py        # 检查文件树与源码同步、用途说明和生成范围
├── test_requirements.py       # 中文需求提取、冲突和未支持条件
├── test_review.py             # 独立审核的状态、证据、重审和事务边界
├── test_runs.py               # 归档回放、防止覆盖和会话隔离
├── test_scout.py              # 寻房、补搜和候选证据归属
├── test_transit.py            # 换乘、经停、末班车和营业时间
├── test_usage_log.py          # 日志关联、隐私字段和报告回放
└── test_workflow.py           # 验证四角色协作、主动纠偏、用户审批和恢复后的实际工具调用
~~~

</details>

<details>
<summary>协议、样例与原型在哪里</summary>

~~~text
docs/
├── README.md                     # 设计文档、开发计划和验收章节索引
├── 05-房源数据与质量排序/        # 筛选和计费输入
│   ├── 房源样例.csv              # 八套教学房源与通勤汇总
│   └── 条款样例.json             # 租约原文、收费条款和证据
├── 06-预约与行程/                # 预约演示数据
│   └── 预约样例.json             # 模拟可约时段和预约反馈
├── 07-用户交互与原型/            # 网页交互演示
│   └── 行程原型.html             # 独立演示行程确认、拒约和改排
├── 11-定位出行与周边核验/        # 地图与配套样例
│   └── transit.json              # 分时线路、站点和营业时间
└── 12-智能体接口与协作协议/      # 四角色联调材料
    ├── 02-房源探索/              # 沿夜班线路补搜的样例
    │   └── night.json            # 夜间交通和候选检索输入
    ├── 05-通信协议/              # 运行时加载的 JSON Schema
    │   ├── protocol.schema.json  # 约束各角色的任务、消息及结果格式
    │   └── tools.schema.json     # 约束业务工具、参数和允许调用的角色
    └── 06-联调样例/              # 离线校验消息与工具协议
        ├── booking.json          # 模拟预约与改期消息
        ├── h03.json              # 费用重算与纠偏消息
        ├── tool-inputs.json      # 按角色验证工具调用的入参
        └── verify_examples.py    # 校验消息、工具权限和无效样例
~~~

</details>

<!-- code-tree:sha256 0548a0fbffbb9f3cc627d3cbfd631079fac79b635f146329fab80d0e47eb9b02 -->

<!-- code-tree:end -->
