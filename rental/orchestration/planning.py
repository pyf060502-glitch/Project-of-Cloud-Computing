"""管家的本地计划工具。宿主只验证提案、保存尚未执行的步骤和签发本轮任务。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rental.orchestration.usage import UsageLog

Action = Literal["search", "audit", "estimate", "price", "revise", "confirm_cost"]
TITLES = {"search": "搜索在租候选", "audit": "核实租约和收费", "estimate": "暂算通勤和费用",
          "price": "核算通勤和完整费用", "revise": "复核新增费用", "confirm_cost": "核定原账单"}


@dataclass(frozen=True)
class Job:
    action: Action
    ids: tuple[str, ...]
    reason: str

    @property
    def role(self) -> str:
        return {"search": "Scout", "audit": "Auditor"}.get(self.action, "Analyst")

    def describe(self, *, include_goal: bool = True) -> dict:
        row = dict(action=self.action, role=self.role, ids=list(self.ids))
        if include_goal:
            row["goal"] = self.reason
        return row


class Step(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    action: Action
    role: Literal["Scout", "Auditor", "Analyst"]
    ids: list[str] = Field(max_length=64)
    goal: str = Field(min_length=1, max_length=180)


class PlanCall(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    tool: Literal["submit_plan", "update_plan", "continue_plan", "delegate_task"]
    revision: int = Field(ge=0, default=0)
    steps: list[Step] = Field(default_factory=list, max_length=20)


class PlanRejected(ValueError):
    """只有宿主定义的错误码可以写入日志并反馈给模型。"""


@dataclass(frozen=True)
class Plan:
    version: int
    revision: int
    jobs: tuple[Job, ...]

    def snapshot(self, *, include_goals: bool = False) -> dict:
        return dict(version=self.version, revision=self.revision,
                    pending=[job.describe(include_goal=include_goals) for job in self.jobs])


@dataclass(frozen=True)
class PlanningTools:
    """只交给管家这两个入口，不暴露记忆、日志、写入状态的句柄。"""
    read_plan: Callable[[], dict]
    call: Callable[[dict], dict]


class Planning:
    """每个会话独占一份队列。修改计划只替换未派发部分。"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._plan = Plan(1, 0, ())
        self._attempted: set[tuple] = set()

    def read(self, version: int) -> Plan:
        if version != self._plan.version:
            return Plan(version, self._plan.revision, ())
        return self._plan

    def commit(self, turn: "PlanningTurn", assignment: dict) -> Job:
        """只在消息、提案及实时范围全部核对后消费首步。拒绝不会覆盖旧计划。"""
        try:
            turn.check_current()
            if (turn.owner is not self or not turn.proposal or turn.assignment != assignment
                    or turn.revision != self._plan.revision):
                raise PlanRejected("STALE_PLAN")
            job = turn.proposal[0]
            identity = turn.identity(job)
            if identity in self._attempted:
                raise PlanRejected("DUPLICATE")
            replaced = len(self.read(turn.version).jobs) if turn.operation == "update_plan" else 0
            self._attempted.add(identity)
            if turn.operation == "delegate_task":
                turn.log("committed", action=job.action, revision=self._plan.revision,
                         pending=len(self.read(turn.version).jobs), replaced=0, listings=len(job.ids))
                return job
            self._plan = Plan(turn.version, turn.revision + 1, turn.proposal[1:])
            turn.log("committed", action=job.action, revision=self._plan.revision,
                     pending=len(self._plan.jobs), replaced=replaced, listings=len(job.ids))
            return job
        except PlanRejected as exc:
            turn.log("rejected", status=str(exc))
            raise


def _check_steps(jobs: tuple[Job, ...], facts: dict) -> None:
    """验证有序依赖。后续步骤的前提即使可预期，也须在真正派发时用新证据复查。"""
    if not jobs or len(jobs) > facts["steps_left"]:
        raise PlanRejected("STEP_BUDGET")
    if facts["slot"] and jobs[0].role != facts["slot"]:
        raise PlanRejected("WRONG_SLOT")
    progress = deepcopy(facts["progress"])
    searched = False
    for job in jobs:
        if job.action == "search":
            if job.ids or facts["exhausted"] or searched:
                raise PlanRejected("SEARCH_SCOPE")
            searched = True
            continue
        if not job.ids or len(set(job.ids)) != len(job.ids) or not set(job.ids) <= progress.keys():
            raise PlanRejected("LISTING_SCOPE")
        for key in job.ids:
            state = progress[key]
            commute = state["commute_known"]
            if job.action == "audit":
                if state["reviewed"] or (facts["contract"] == "late" and not commute):
                    raise PlanRejected("AUDIT_ORDER")
                # 未来审核的结论未知，不能提前假定没有附加费。
                state.update(reviewed=True, risk="AWAITING_REVIEW", has_fees=None)
            elif job.action == "estimate":
                if facts["contract"] == "first" or state["reviewed"] or commute:
                    raise PlanRejected("ESTIMATE_ORDER")
                state.update(commute_known=True, cost="PENDING")
            else:
                if state["risk"] not in {"VERIFIED", "AWAITING_REVIEW"} or state["cost_checked"]:
                    raise PlanRejected("REVIEW_REQUIRED")
                if (commute and job.action == "price") or (not commute and job.action != "price"):
                    raise PlanRejected("COMMUTE_DEPENDENCY")
                if commute and state["has_fees"] is not None and (job.action == "revise") != state["has_fees"]:
                    raise PlanRejected("FEE_DEPENDENCY")
                state.update(cost_checked=True, commute_known=True)


class PlanningTurn:
    """绑定一次 Coordinator TASK。read_plan 后可提交一个提案，校验失败时允许更正。"""

    def __init__(self, owner: Planning, *, version: int, task_id: str, facts: dict, usage: UsageLog,
                 check_current: Callable[[], None], bind_assignment: Callable[[Job], dict]):
        self.owner, self.version, self.task_id = owner, version, task_id
        self.facts, self.usage = facts, usage
        self.check_current, self.bind_assignment = check_current, bind_assignment
        self.revision = owner.read(version).revision
        self.proposal: tuple[Job, ...] = ()
        self.assignment: dict | None = None
        self.operation = ""

    def log(self, event: str, **details) -> None:
        self.usage.record("planning", event, self.version, task_id=self.task_id,
                          role="Coordinator", **details)

    def identity(self, job: Job) -> tuple:
        scope = frozenset(job.ids) if job.ids else self.facts["seen"]
        return self.version, job.action, scope

    def read_plan(self) -> dict:
        self.check_current()
        plan = self.owner.read(self.version)
        self.revision = plan.revision
        self.log("read_plan", revision=self.revision, pending=len(plan.jobs))
        return plan.snapshot(include_goals=True)

    def call(self, payload: dict) -> dict:
        try:
            self.check_current()
            try:
                command = PlanCall.model_validate(payload)
            except ValidationError:
                raise PlanRejected("INVALID_COMMAND") from None
            self.log(command.tool, revision=command.revision, steps=len(command.steps))
            plan = self.owner.read(self.version)
            if self.proposal or self.revision != plan.revision or command.revision != self.revision:
                raise PlanRejected("STALE_PLAN")
            if command.tool == "continue_plan":
                if command.steps or not plan.jobs:
                    raise PlanRejected("NO_PENDING_STEP")
                jobs = plan.jobs
            else:
                if command.tool == "delegate_task":
                    if len(command.steps) != 1:
                        raise PlanRejected("ONE_ASSIGNMENT_REQUIRED")
                elif (command.tool == "submit_plan") != (self.revision == 0) or not command.steps:
                    raise PlanRejected("WRONG_OPERATION")
                jobs = tuple(Job(s.action, tuple(s.ids), s.goal) for s in command.steps)
                if any(j.role != s.role for j, s in zip(jobs, command.steps)):
                    raise PlanRejected("ROLE_SCOPE")
            _check_steps(jobs, self.facts)
            if self.identity(jobs[0]) in self.owner._attempted:
                raise PlanRejected("DUPLICATE")
            self.assignment = self.bind_assignment(jobs[0])
            self.proposal, self.operation = jobs, command.tool
            return deepcopy(self.assignment)
        except PlanRejected as exc:
            self.log("rejected", status=str(exc))
            raise
