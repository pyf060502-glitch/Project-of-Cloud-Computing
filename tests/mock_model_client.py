"""仅供离线测试。按顺序回放文本、异常或依赖当前请求的函数。"""

from rental.agents.model import ModelRequest, ModelResponse


class MockModelClient:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        step = next(self.steps, None)
        if step is None:
            raise AssertionError("意外的额外模型调用")
        if isinstance(step, Exception):
            raise step
        return ModelResponse(content=step(request) if callable(step) else step,
                             model="simulated-v1", input_tokens=10, output_tokens=5)
