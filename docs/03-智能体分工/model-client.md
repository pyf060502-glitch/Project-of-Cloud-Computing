# 模型客户端接入（A/B）

原有 Agent.run 和 run_checked 只定义任务和结果边界。本次新增可注入的同步 ModelClient.generate，
不改变 v1.0 消息、工具权限或旧调用方，无需迁移。A 提供 BusinessAgent，B 在
`rental/adapters/model_client.py` 接入供应商，管家可复用客户端并自行提供决策格式。
验收时用测试客户端先请求 get_listing，再引用工具证据返回角色结果。越权批次不得调用任何工具。

## B 的接入方式

```python
from rental.agents import run_checked
from rental.agents.model import ModelClient, ModelRequest, ModelResponse, ModelUnavailable
from rental.agents.runtime import BusinessAgent
from rental.schemas import Role

def dispatch(client: ModelClient, message, context, handlers):
    agent = BusinessAgent(Role(message.recipient), client)
    return run_checked(agent, message, context, handlers)
```

- 实现 `generate(self, request: ModelRequest) -> ModelResponse`。仅把 system_prompt 放在系统消息中，
  其余业务字段用 `request.model_dump(mode="json", exclude={"system_prompt", "timeout_seconds"})`
  作为不可信 JSON 数据发送。tools 是工具名到参数 Schema 的映射，result_schema 是本角色 Result 的 Schema。
- 一次请求只调用一次模型。设置 SDK 总超时不超过 timeout_seconds，关闭自动重试、自动工具执行和原文日志。
  超时抛 TimeoutError，连接或供应商错误转 ModelUnavailable。运行时在调用前后核对截止时间，
  无法强制中断阻塞的 SDK。返回原始 JSON 文本 content、实际模型版本 model、input_tokens 和 output_tokens。
- 业务模型只能提议 `{"action":"tools","calls":[{"name":"get_listing","args":{"listing_id":"L1"}}]}`
  或 `{"action":"finish","result":{"status":"BLOCKED","summary":"缺少证据","evidence_refs":[],"output":null,"request":null}}`。
  observations 按顺序保留已完成查询及证据。每次派发最多两批工具，另有一次格式补正，最多四次模型调用。
  未授权、超时、工具失败会挂起，补正失败返回 FAILED。管家不使用 BusinessAgent。
- 宿主先裁剪任务、上下文和工具数据，清理自由文本中的个人信息。框架额外剔除部分常见敏感键。
  Scout 从搜索结果获得房源范围，也可由宿主用 context.listing_ids 预授权。其他角色取 task.input.listing_ids。
  宿主绑定当前任务的工具，负责授权、证据时效、复算、全局预算扣减和写入。框架只检查本次额度、
  已知引用及协议结构，结果仍为待核实提案。可注入 clock 和 record 回调，record 仅接收调用指标与失败代码。
- 离线运行 `python -m unittest discover -s tests -p test_agent_runtime.py -v`。
  测试替身在 tests/mock_model_client.py，生产代码不导入。离线结果不能作为真实模型实验结果。
