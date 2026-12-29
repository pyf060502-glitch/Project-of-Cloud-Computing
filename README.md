# Project-of-Cloud-Computing

大学生租房多智能体系统 · 云计算课程项目

命令行可以在八套教学房源中完成检索、核验、费用纠偏、补搜和排序。默认使用离线模型替身，可选接入模型服务。地图、预约和网页尚未接入运行流程。开发前先读 [AGENTS.md](AGENTS.md)，A 使用 `dev-a`，B 使用 `dev-b`。

## 本地运行

在仓库根目录使用 PowerShell 运行。建议 Python 3.11 或 3.12。首次创建环境并安装依赖，后续命令可离线执行。

~~~powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 -m rental
.\.venv\Scripts\python.exe -X utf8 -m rental find
.\.venv\Scripts\python.exe -X utf8 -m rental find "我在望京上班，月总预算3200元，签约最多15000元，通勤最多45分钟，找两套" --all
.\.venv\Scripts\python.exe -X utf8 -m evaluation.harness
.\.venv\Scripts\python.exe -X utf8 -m evaluation.compare
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
~~~

第一次运行建议先看 `find` 中哪条合同改变了月总费用，再比较 `--contract first` 和 `--contract late`。详见[最小 Harness 运行与评价](docs/14-Harness运行与评价/README.md)，含可选模型配置、SQLite 报告回放、条件变化与固定轮询对照。

## 目录与开发约定

| 路径 | 用途 |
| --- | --- |
| rental/__main__.py、rental/application.py | 数据检查、中文找房、回放入口和教学会话组装 |
| rental/schemas.py | Pydantic 2 公共模型，运行时读取 docs/12 下的消息和工具 Schema，部署时须一并保留 |
| rental/agents/、rental/tools/ | 四个角色、业务角色执行循环及证据工具 |
| rental/orchestration/ | 按可执行任务调度，签发消息，核对原件和重排 |
| rental/store/、evaluation/ | 运行报告归档、独立验收与调度对照 |
| rental/adapters/demo.py | 读取 docs 下的原始 CSV 和 JSON，检查房源、条款及时段关联。CSV 字段保留字符串 |
| tests/ | 样例读取与角色协议一致性测试 |
| docs/ | [设计总览](docs/README.md)、原始样例、通信协议及交互原型 |

后续按[架构规划](docs/02-系统架构与接口/README.md)逐步接入预约、页面与运行中断恢复。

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
