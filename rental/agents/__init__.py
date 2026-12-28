"""独立调用和协作调度共用的角色接口。"""

from typing import Callable, Mapping, Protocol
from uuid import uuid4

from rental.schemas import (
    Message, Record, Result, Role, Task, ToolCall, ToolResponse, check_payload,
)

Tools = Mapping[str, Callable[[Record], ToolResponse]]
Handlers = Mapping[str, Callable[[ToolCall], ToolResponse]]


class Agent(Protocol):
    role: Role

    def run(self, task: Task, context: Record, tools: Tools) -> Result:
        """只接收获准的上下文和工具，返回交由宿主校验的提案。"""
        ...


def _bind(message: Message, name: str, handler: Callable[[ToolCall], ToolResponse]):
    def invoke(args: Record) -> ToolResponse:
        call = ToolCall(call_id=uuid4().hex, session_id=message.session_id,
                        task_id=message.task_id, constraint_version=message.constraint_version,
                        role=message.recipient, name=name, args=args)
        call.check_task(message)
        response = handler(call)
        if not isinstance(response, ToolResponse):
            raise TypeError("工具必须返回 ToolResponse")
        response.check_call(call)
        return response
    return invoke


def run_checked(agent: Agent, message: Message, context: Record, handlers: Handlers) -> Result:
    """宿主先裁剪上下文并绑定受控工具。独立调用和调度共用该入口。"""
    if message.type != "TASK" or message.recipient != agent.role.value:
        raise ValueError("任务角色不匹配")
    task = Task.model_validate(message.payload)
    check_payload(task.model_dump(mode="json", exclude_unset=True), agent.role.value + "Task")
    allowed = ToolCall.allowed_names(agent.role)
    tools = {name: _bind(message, name, handler) for name, handler in handlers.items()
             if name in allowed}
    result = agent.run(task, context, tools)
    if not isinstance(result, Result):
        raise TypeError("Agent.run 必须返回 Result")
    check_payload(result.model_dump(mode="json"), message.recipient + "Result")
    return result
