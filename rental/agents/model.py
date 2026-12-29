"""供应商无关的模型边界。客户端只生成文本，绝不执行工具。"""

from typing import Literal, Protocol, Union

from pydantic import BaseModel, Field, TypeAdapter

from rental.schemas import Contract, Record, Result, Role


class _Strict(BaseModel):
    model_config = Contract.model_config


class ToolProposal(_Strict):
    name: str = Field(min_length=1)
    args: Record


class ToolBatch(_Strict):
    action: Literal["tools"]
    calls: list[ToolProposal] = Field(min_length=1)


class Finish(_Strict):
    action: Literal["finish"]
    result: Result


decision = TypeAdapter(Union[ToolBatch, Finish])


class ModelRequest(_Strict):
    role: Role
    system_prompt: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    task: Record
    context: Record
    tools: dict[str, Record]
    result_schema: Record
    observations: list[Record]
    rounds_left: int = Field(ge=0)
    calls_left: int = Field(ge=0)
    repair_hint: str = ""
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)


class ModelResponse(_Strict):
    content: str
    model: str = Field(min_length=1)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class ModelUnavailable(Exception):
    """适配器将供应商异常转换为此异常，超时使用 TimeoutError。"""


class ModelClient(Protocol):
    def generate(self, request: ModelRequest) -> ModelResponse:
        """在 timeout_seconds 内返回一条回复，不在客户端重试或执行提案。"""
        ...
