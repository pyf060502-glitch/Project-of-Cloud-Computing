"""独立调用和协作调度共用的角色接口。"""

from enum import Enum
from typing import Callable, Mapping, Protocol


class Role(str, Enum):
    COORDINATOR = "Coordinator"
    SCOUT = "Scout"
    ANALYST = "Analyst"
    AUDITOR = "Auditor"


Record = Mapping[str, object]


class Agent(Protocol):
    role: Role

    def run(self, task: Record, context: Record,
            tools: Mapping[str, Callable[..., Record]]) -> Record:
        """只接收获准的上下文和工具，返回交由宿主校验的提案。"""
        ...
