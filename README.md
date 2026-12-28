# Project-of-Cloud-Computing

大学生租房多智能体系统 · 云计算课程项目

目前可以离线检查教学样例、消息、角色和工具契约。智能体推理、调度和真实预约尚未接入。开发前先读 [AGENTS.md](AGENTS.md)，A 使用 `dev-a`，B 使用 `dev-b`。

## 本地运行

在仓库根目录使用 PowerShell 运行。建议 Python 3.11 或 3.12。首次创建环境并安装依赖，后两条命令可离线执行。

~~~powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 -m rental
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
~~~

当前演示数据包含 8 套房源、8 份租约和 3 个看房时段。入口只读取本地文件。

## 目录与开发约定

| 路径 | 用途 |
| --- | --- |
| rental/__main__.py | 离线数据检查入口 |
| rental/schemas.py | Pydantic 2 公共模型，运行时读取 docs/12 下的消息和工具 Schema，部署时须一并保留 |
| rental/agents/ | 四个角色的名称和通用调用接口，具体角色按需添加 |
| rental/adapters/demo.py | 读取 docs 下的原始 CSV 和 JSON，检查房源、条款及时段关联。CSV 字段保留字符串 |
| tests/ | 样例读取与角色协议一致性测试 |
| docs/ | [设计总览](docs/README.md)、原始样例、通信协议及交互原型 |

后续按[架构规划](docs/02-系统架构与接口/README.md)在 rental 下逐步增加 tools、orchestration、booking、store 和 views。每个模块随首个功能及其测试一起加入。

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
