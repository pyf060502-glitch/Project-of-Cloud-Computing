"""逐步派发和自动运行使用同一个状态机，允许业务证据改变下一步。"""

from collections import Counter
from copy import deepcopy
from time import monotonic

from rental.agents.coordinator import Coordinator
from rental.agents.model import ModelUnavailable
from rental.orchestration.context import coordinator_context
from rental.orchestration.dispatch import Dispatcher
from rental.orchestration.planning import TITLES, Job, Plan, Planning
from rental.schemas import Result

ROTATION = ("Scout", "Analyst", "Auditor")


class Harness:
    def __init__(self, host: Dispatcher, coordinator: Coordinator, count: int,
                 *, contract: str = "auto", page_size: int = 5,
                 exhaustive: bool = False, simulated_places: bool = False, strategy: str = "dynamic"):
        if contract not in {"auto", "first", "late"} or count < 1 or not 1 <= page_size <= 8:
            raise ValueError("无效的找房配置")
        self.host, self.coordinator = host, coordinator
        self.count, self.contract, self.page_size = count, contract, page_size
        self.exhaustive, self.simulated_places = exhaustive, simulated_places
        if strategy not in {"dynamic", "round_robin"}:
            raise ValueError("未知调度策略")
        self.strategy = strategy
        self.events: list[dict] = []
        self.disputes: dict[str, dict] = {}
        self.out_of_range: set[str] = set()
        self.status, self.reason = "RUNNING", ""
        self.trace: list[dict] = []
        self.started = monotonic()
        self.exhausted = False
        self.gaps: set[str] = set()
        self.planning = Planning(host.session_id)
        self.ranking = host.rank()

    def tighten_commute(self, minutes: int) -> None:
        """仅收紧单程上限。出行事实、费用、租约仍有效，重新判断是否达标。"""
        h = self.host
        values = h.constraints.model_dump(mode="json", exclude_unset=True)
        previous = values["work"]["commute_limit_min"]
        if self.status != "RUNNING" or type(minutes) is not int or not 0 < minutes < previous:
            raise ValueError("只支持在运行中收紧通勤上限")
        values["work"]["commute_limit_min"] = minutes
        h.constraints = type(h.constraints).model_validate(values)
        h.version += 1
        for key, row in h.rows.items():
            h.rows[key] = row.model_copy(update={"constraint_version": h.version})
        self.out_of_range = {k for k, fare in h.fares.items()
                             if fare.commute_min is not None and fare.commute_min > minutes}
        self.events.append(dict(after=len(self.trace), kind="COMMUTE_CHANGED", before=previous,
                                limit=minutes, version=h.version, excluded=sorted(self.out_of_range),
                                reused_fares=[f.record_id for f in h.fares.values()]))
        self.ranking = h.rank()
        h.usage.record("planning", "constraints_changed", h.version,
                       excluded=len(self.out_of_range), retained_fares=len(h.fares))

    def dispute_monthly(self, listing_id: str, claimed_fen: int) -> None:
        """一条无依据的金额说法只产生待核问题，不能写入账单。"""
        row = self.host.rows.get(listing_id)
        if (self.status != "RUNNING" or not row or type(claimed_fen) is not int or claimed_fen < 0
                or listing_id in self.disputes):
            raise ValueError("只能对当前候选提出一次有效的月总质疑")
        self.disputes[listing_id] = dict(status="PENDING", claimed_fen=claimed_fen)
        self.events.append(dict(after=len(self.trace), kind="UNVERIFIED_AMOUNT", listing_id=listing_id,
                                claimed_fen=claimed_fen))
        self._verify_disputes()

    def _verify_disputes(self) -> None:
        for key, dispute in self.disputes.items():
            row = self.host.rows[key]
            if dispute["status"] != "PENDING" or not row.cost_eval or row.cost_eval.state != "VERIFIED":
                continue
            ref = row.bill["cost_ref"]
            amount = self.host.evidence[ref]["result"]["data"]["monthly_fen"]
            status = "SUPPORTED" if dispute["claimed_fen"] == amount else "REJECTED"
            dispute.update(status=status, actual_fen=amount, cost_ref=ref)
            self.events.append(dict(after=len(self.trace), kind=status, listing_id=key, cost_ref=ref))

    def next_plan(self) -> Plan:
        """只读管家已提交的剩余计划。预览不会生成任务或调用模型。"""
        return self.planning.read(self.host.version)

    def _plan_report(self) -> dict:
        eligible = [row["listing_id"] for row in self.ranking["items"]]
        return dict(self.next_plan().snapshot(), target=self.count, eligible_ids=eligible,
                    remaining=max(0, self.count - len(eligible)), memory_revision=self.host.memory.revision)

    def _stop(self, status: str, reason: str) -> None:
        self.status, self.reason = status, reason
        self.host.usage.record("planning", "stopped", self.host.version, status=status,
                               dispatches=len(self.trace))

    def _execute(self, job: Job) -> Result:
        h = self.host
        if job.action == "search":
            result = h.scout(self.page_size, goal=job.reason)
            if result.output:
                self.exhausted = result.output["exhausted"]
                for row in result.output["excluded"]:
                    if "place_id" in row["reason"]:
                        self.gaps.add("place_id")
            return result
        if job.action == "audit":
            return h.audit(list(job.ids), goal=job.reason)
        return h.analyze(list(job.ids), cost_only=job.action in {"revise", "confirm_cost"}, goal=job.reason)

    def step(self) -> None:
        if self.status != "RUNNING":
            return
        h = self.host
        left = (h.deadline - h.clock()).total_seconds()
        if left <= 0:
            self._stop("BLOCKED", "超过执行期限")
            return
        turns = len(self.trace) + h.idle_turns
        try:
            # 第一项业务操作始终是构建上下文。此时没有读取、生成或修改计划。
            facts, refs = coordinator_context(
                h.memory, h.constraints, h.version, target=self.count,
                eligible_ids=[row["listing_id"] for row in self.ranking["items"]],
                excluded=self.out_of_range, disputed=[k for k, d in self.disputes.items() if d["status"] == "PENDING"],
                contract=self.contract, exhaustive=self.exhaustive, exhausted=self.exhausted,
                slot=ROTATION[turns % len(ROTATION)] if self.strategy == "round_robin" else None,
                steps_left=h.max_steps-turns, tool_calls_left=h.max_tools-len(h.calls),
                last=self.trace[-1] if self.trace else None)
            enough = len(facts["eligible_ids"]) >= self.count
            if not facts["progress"] and (self.exhausted or (enough and not self.exhaustive)):
                if enough:
                    self._stop("COMPLETE", "已达到目标数量，按已核验候选排序")
                elif self.gaps or self.ranking["pending"]:
                    self._stop("PARTIAL", "缺少有效证据，需补充资料")
                else:
                    self._stop("PARTIAL", "当前授权范围已查尽，合格数量不足")
                return
            if facts["steps_left"] <= 0 or facts["tool_calls_left"] <= 0:
                self._stop("BLOCKED", "派发或工具额度已耗尽")
                return
            decision = h.plan(self.coordinator, self.planning, facts, refs, self.page_size)
            if decision is None:
                self.events.append(dict(after=len(self.trace), kind="IDLE", role=facts["slot"], turn=turns+1))
                h.usage.record("planning", "idle", h.version, role=facts["slot"])
                h.idle_turns += 1
                return
            job, operation, revision = decision
            start = len(h.calls)
            previous = {k: h.rows[k].bill for k in job.ids}
            result = self._execute(job)
            proposal, msg, reply = h.messages[-3:]
            changes = []
            for key in job.ids:
                old, new = previous[key], h.rows[key].bill
                if new and old != new:
                    changes.append(dict(listing_id=key, before_fen=old and old["monthly_fen"],
                                        after_fen=new["monthly_fen"], basis=new["basis"],
                                        previous_ref=old and old["cost_ref"], cost_ref=new["cost_ref"]))
            self.trace.append(dict(step=len(self.trace)+1, turn=turns+1, version=h.version,
                                   role=job.role, action=job.action,
                                   decision=proposal.payload["output"]["action"],
                                   reason=TITLES[job.action] if self.coordinator.client else job.reason,
                                   listing_ids=list(job.ids), status=result.status,
                                   task_id=msg.task_id, message_id=msg.message_id, reply_to=reply.reply_to,
                                   coordinator_task_id=proposal.task_id, plan_revision=revision,
                                   plan_tool=operation, memory_revision=facts["memory_revision"],
                                   pending_actions=[item.action for item in self.next_plan().jobs],
                                   depends_on=h.memory.sources(msg.payload["evidence_refs"], h.version),
                                   tools=[c.name for c in h.calls[start:]], changes=changes,
                                   evidence_refs=result.evidence_refs))
            h.usage.record("planning", "result", h.version, task_id=msg.task_id, role=job.role,
                           action=job.action, status=result.status, tools=len(h.calls) - start)
            if result.status in {"FAILED", "BLOCKED"} or result.output is None:
                failure = h.metrics[-1].get("failure") if h.metrics else None
                self._stop("BLOCKED", failure or "业务角色未返回有效结果，请检查工具额度与资料")
                return
            self.ranking = h.rank()
            self._verify_disputes()
            if any(not r["evidence_refs"] or not set(r["evidence_refs"]) <= h.evidence.keys()
                   for r in self.ranking["items"]):
                raise ValueError("排名含未登记证据")
            if self.gaps and not h.rows:
                self._stop("PARTIAL", "房源缺少地点编号，不能核验通勤")
        except (TimeoutError, ModelUnavailable, ConnectionError):
            self._stop("BLOCKED", "模型不可用或超时")
        except (ValueError, LookupError, TypeError):
            # 校验失败时不信任本次写入，也不把供应商原文带到界面。
            self._stop("BLOCKED", "管家提案、角色回复或工具证据校验失败")

    def run(self) -> dict:
        while self.status == "RUNNING":
            self.step()
        return self.report()

    def report(self) -> dict:
        h = self.host
        usage = h.metrics + self.coordinator.usage
        counts = Counter(c.name for c in h.calls)
        stats = dict(dispatches=len(self.trace), idle_turns=h.idle_turns, tools=len(h.calls),
                     tools_by_name=dict(counts),
                     searches=counts["search_listings"], candidates=len(h.rows),
                     revisions=sum(len(t["changes"]) for t in self.trace if t["action"] == "revise"),
                     model_calls=len(usage) if self.coordinator.client else 0,
                     input_tokens=sum(m.get("input_tokens") or 0 for m in usage),
                     output_tokens=sum(m.get("output_tokens") or 0 for m in usage),
                     elapsed_ms=round((monotonic()-self.started)*1000))
        stats["tokens"] = stats["input_tokens"] + stats["output_tokens"]
        return deepcopy(dict(session_id=h.session_id, status=self.status, reason=self.reason, count=self.count,
                    strategy=self.strategy, events=self.events, disputes=self.disputes,
                    mode="live" if self.coordinator.client else "offline", contract=self.contract,
                    constraints=h.constraints.model_dump(mode="json", exclude_unset=True),
                    source=h.snapshot.source_version, simulated_places=self.simulated_places,
                    exhaustive=self.exhaustive, exhausted=self.exhausted, gaps=sorted(self.gaps),
                    trace=self.trace, evidence_index=h.memory.evidence_index(),
                    plan=self._plan_report(), usage_log=h.usage.snapshot(),
                    metrics=stats, ranking=self.ranking,
                    recommendations=self.ranking["items"][:self.count] if self.status != "BLOCKED" else []))
