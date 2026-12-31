"""单会话、单条件版本的业务宿主。派发次序由外层管家决定。"""

from copy import deepcopy
from datetime import datetime
from typing import Callable
from uuid import uuid4

from rental.adapters.demo import DemoSnapshot
from rental.agents import Handlers, run_checked
from rental.agents.analyst import AnalystAgent
from rental.agents.auditor import AuditorAgent
from rental.agents.coordinator import Coordinator
from rental.agents.model import ModelClient
from rental.agents.scout import ScoutAgent
from rental.orchestration.context import business_context, constraints_for
from rental.orchestration.memory import SessionMemory
from rental.orchestration.planning import Job, Planning, PlanningTools, PlanningTurn, PlanRejected
from rental.orchestration.usage import UsageLog
from rental.ranking import rank_candidates
from rental.schemas import (
    Commute, Constraints, Message, RankingCandidate, RankingClaim, Result, ToolCall, ToolResponse,
)
from rental.tools.analyst import AnalystTools
from rental.tools.clauses import OPTIONAL, ClauseTools
from rental.tools.listings import ScoutTools, demo_ads


class Dispatcher:
    """负责消息信封、工具绑定和证据登记。每个实例独占一份会话记忆。"""

    def __init__(self, snapshot: DemoSnapshot, constraints: Constraints, client: ModelClient,
                 session_id: str, clock: Callable[[], datetime], deadline: datetime,
                 max_steps: int, max_tools: int):
        if deadline.utcoffset() is None or clock().utcoffset() is None:
            raise ValueError("时钟与截止时间必须带时区")
        self.snapshot = snapshot
        self.constraints = constraints.model_copy(deep=True)
        self.client, self.session_id, self.clock = client, session_id, clock
        self.deadline, self.max_steps, self.max_tools = deadline, max_steps, max_tools
        self.version = 1
        self.idle_turns = 0
        self.usage = UsageLog(session_id)
        self.memory = SessionMemory(session_id)
        # 保留现有集成与评测的访问路径，所有集合都由同一份记忆持有。
        self.rows, self.bills = self.memory.rows, self.memory.bills
        self.fares, self.reviews = self.memory.fares, self.memory.reviews
        self.evidence = self.memory.evidence
        self.calls: list[ToolCall] = []
        self.messages: list[Message] = []
        self.metrics: list[dict] = []

    def _task(self, role: str, goal: str, inputs: dict, refs=()) -> Message:
        now = self.clock()
        # 每个工作步骤含一次管家决策及最多一次业务派发。
        steps = self.max_steps - self.idle_turns - sum(
            m.type == "TASK" and m.recipient != "Coordinator" for m in self.messages)
        calls = self.max_tools - len(self.calls)
        if steps <= 0 or calls <= 0 or now >= self.deadline:
            raise ValueError("派发、工具或时间预算已耗尽")
        constraints = constraints_for(role, self.constraints)
        refs = list(dict.fromkeys(refs))
        self.memory.sources(refs, self.version, inputs.get("listing_ids", ()))
        return Message(
            protocol_version="1.0", session_id=self.session_id, constraint_version=self.version,
            seq=len(self.messages) + 1, at=now.isoformat(), type="TASK", sender="Host",
            task_id=uuid4().hex, message_id=uuid4().hex, recipient=role, reply_to=None,
            payload=dict(goal=goal, constraints=constraints, input=inputs,
                         evidence_refs=refs,
                         budget_left=dict(dispatches=steps, tool_calls=calls,
                                          deadline=self.deadline.isoformat())))

    def _dispatch(self, msg: Message, agent_type: type, context: dict, handlers: Handlers) -> Result:
        def trace(handler):
            def invoke(call: ToolCall) -> ToolResponse:
                if msg.constraint_version != self.version or msg.session_id != self.session_id:
                    raise ValueError("旧任务不能继续执行工具")
                if len(self.calls) >= self.max_tools or self.clock() >= self.deadline:
                    raise ValueError("工具预算或时间耗尽")
                call.check_task(msg)
                self.calls.append(call)
                response = handler(call)
                if msg.constraint_version != self.version or self.clock() >= self.deadline:
                    raise ValueError("工具返回时条件已变化或超过执行期限")
                self.memory.observe(call, response)
                return response
            return invoke

        def record(event):
            self.metrics.append(dict(event, task_id=msg.task_id))

        agent = agent_type(self.client, clock=self.clock, record=record)
        visible = business_context(msg, context)
        self._log_context(msg, visible)
        result = run_checked(agent, msg, visible, {k: trace(v) for k, v in handlers.items()})
        return self._reply(msg, result)

    def _log_context(self, msg: Message, visible: dict) -> None:
        self.usage.record("context", "built", msg.constraint_version, task_id=msg.task_id,
                          role=msg.recipient, fields=len(visible), constraints=len(msg.payload["constraints"]),
                          refs=len(msg.payload["evidence_refs"]), calls_left=msg.payload["budget_left"]["tool_calls"])

    def _reply(self, msg: Message, result: Result) -> Result:
        reply = Message(**{**msg.model_dump(), "type": "RESULT", "sender": msg.recipient,
                           "recipient": "Host", "reply_to": msg.message_id, "seq": msg.seq + 1,
                           "message_id": uuid4().hex, "at": self.clock().isoformat(),
                           "payload": result.model_dump(mode="json")})
        checked = reply.check_reply(msg)
        self.messages.extend((msg, reply))
        if msg.constraint_version != self.version or (checked.output is not None and self.clock() >= self.deadline):
            raise ValueError("派发结果已过期或条件已变化")
        return checked

    def _assignment(self, job: Job, limit: int) -> dict:
        """管家决定目标和范围。具体授权输入由宿主从当前证据重新绑定。"""
        if job.action == "search":
            args = self._search_scope(limit)
        elif job.action == "audit":
            args = self._audit_scope(list(job.ids))
        else:
            args = self._cost_scope(list(job.ids), job.action in {"revise", "confirm_cost"})
        return dict(role=job.role, goal=job.reason, input=args)

    def plan(self, coordinator: Coordinator, planning: Planning, facts: dict,
             refs: list[str], limit: int) -> tuple[Job, str, int] | None:
        allowed = ["DELEGATE", "REPLAN"]
        if facts["slot"]:
            allowed.append("WAIT")
        inputs = dict(eligible_ids=facts["eligible_ids"], locked_request_ids=[],
                      observations=[], open_issue_ids=facts["disputed"], allowed_actions=allowed)
        msg = self._task("Coordinator", "依据目标和调查结果，自主委派或更新租房计划", inputs, refs)
        context = dict(facts=deepcopy(facts), seconds=(self.deadline-self.clock()).total_seconds(),
                       has_plan=bool(planning.read(self.version).revision))
        self._log_context(msg, context["facts"])

        def check_current():
            if (planning.session_id != self.session_id or msg.session_id != self.session_id
                    or facts["version"] != self.version or self.memory.revision != facts["memory_revision"]
                    or facts["constraints"] != constraints_for("Coordinator", self.constraints)):
                raise PlanRejected("STALE_CONTEXT")
            dispatched = sum(m.type == "TASK" and m.recipient != "Coordinator" for m in self.messages)
            if (self.clock() >= self.deadline or len(self.calls) >= self.max_tools
                    or dispatched + self.idle_turns + facts["steps_left"] != self.max_steps
                    or len(self.calls) + facts["tool_calls_left"] != self.max_tools):
                raise PlanRejected("BUDGET_EXPIRED")

        turn = PlanningTurn(planning, version=self.version, task_id=msg.task_id, facts=facts,
                            usage=self.usage, check_current=check_current,
                            bind_assignment=lambda job: self._assignment(job, limit))
        # 控制工具与 v1.0 业务 ToolCall 分开绑定。模型不能直接取得宿主句柄。
        agent = coordinator.with_planning(PlanningTools(turn.read_plan, turn.call))
        result = self._reply(msg, run_checked(agent, msg, context, {}))
        output = result.output or {}
        if output.get("action") == "WAIT" and facts["slot"] and not turn.proposal:
            return None
        expected = "REPLAN" if turn.operation == "update_plan" else "DELEGATE"
        if output.get("action") != expected or len(output.get("assignments", [])) != 1:
            raise ValueError("计划操作与派发请求不一致")
        job = planning.commit(turn, output["assignments"][0])
        return job, turn.operation, planning.read(self.version).revision

    def _spec_refs(self, ids: list[str]) -> list[str]:
        rows = self.memory.candidates(ids, self.version)
        return [ref for row in rows for ref in row.spec_eval.evidence_refs]

    def _search_scope(self, limit: int) -> dict:
        return dict(area_ids=["Z1"], source_ids=["DEMO"], exclude_ids=list(self.rows), limit=limit)

    def scout(self, limit: int, *, goal: str | None = None) -> Result:
        inputs = self._search_scope(limit)
        msg = self._task("Scout", goal or ("按原硬条件补搜" if self.rows else "寻找在租候选"), inputs)
        tools = ScoutTools(msg, demo_ads(self.snapshot), clock=self.clock)
        result = self._dispatch(msg, ScoutAgent, {}, tools.handlers)
        additions = {}
        for item in (result.output or {}).get("candidates", []):
            key, refs = item["listing_id"], item["evidence_refs"]
            if (key not in self.snapshot.listings or key in self.rows or key in additions
                    or not set(refs) <= tools.evidence.keys()):
                raise ValueError("房源或检索证据不属于本次任务")
            listing = self.snapshot.listings[key]
            sources = [tools.evidence[ref] for ref in refs]
            live = [entry for s in sources if s["call"]["name"] == "check_availability"
                    for entry in s["result"]["data"]["items"] if entry["listing_id"] == key]
            if (not live or live[-1]["state"] != "AVAILABLE" or item["place_id"] != listing.place_id
                    or not any(s["call"]["name"] == "get_listing"
                               and s["call"]["args"]["listing_id"] == key for s in sources)):
                raise ValueError("缺少本房源有效的详情或在租证据")
            additions[key] = RankingCandidate(
                session_id=msg.session_id, constraint_version=msg.constraint_version, listing=listing,
                expires_at=datetime.fromisoformat(live[-1]["expires_at"].replace("Z", "+00:00")),
                spec_eval=RankingClaim(state="VERIFIED", evidence_refs=refs))
        self.memory.add_candidates(additions)
        self.usage.record("memory", "candidates", self.version, task_id=msg.task_id, added=len(additions))
        return result

    def _audit_scope(self, ids: list[str]) -> dict:
        claims = ["CL-" + self.rows[k].bill["cost_ref"] for k in ids if self.rows[k].bill]
        return dict(listing_ids=ids, document_refs=[], reply_refs=[], claim_refs=claims)

    def audit(self, ids: list[str], *, goal: str | None = None) -> Result:
        refs = self._spec_refs(ids)
        owners = {}
        for key in ids:
            bill = self.rows[key].bill
            if bill:
                refs.append(bill["cost_ref"])
                owners["CL-" + bill["cost_ref"]] = key
        msg = self._task("Auditor", goal or "核实租约、风险与强制收费", self._audit_scope(ids), refs)
        tools = ClauseTools(msg, self.snapshot, clock=self.clock)
        context = dict(tools.context, claim_listings=owners)
        result = self._dispatch(msg, AuditorAgent, context, tools.handlers)
        updates, issued = {}, {}
        for review in (result.output or {}).get("reviews", []):
            key = review["listing_id"]
            sources = review["evidence_refs"]
            if (key not in ids or key in updates or not set(sources) <= set(result.evidence_refs)
                    or any(tools.evidence.get(ref, {}).get("listing_id") != key for ref in sources)):
                raise ValueError("租约证据与房源不匹配")
            for ref in sources:
                self.evidence.setdefault(ref, dict(tools.evidence[ref], session_id=msg.session_id))
            status = {"CLEAR": "VERIFIED", "BLOCK": "REJECTED", "UNKNOWN": "PENDING"}[review["verdict"]]
            # 试点只自动接纳无条件的教学条款。可选和必付写在一起时，
            # 不能用“未提取到费用”证明没有强制收费。
            lease = self.snapshot.leases.get(key)
            reason = None
            if status == "VERIFIED" and (not lease or any(OPTIONAL.search(s) for _, s in lease.clauses)):
                status = "PENDING"
                reason = "租约缺失或含可选/减免条款，需进一步核实"
            if status == "VERIFIED":
                issued[key] = tools.fee_review_for(result, key, expires_at=self.deadline)
            risk = RankingClaim(state=status, evidence_refs=sources, reason=reason)
            # 即便上一份审核没有附加费，新结论也需要重算核费，沿用通勤依据。
            updates[key] = self.rows[key].model_copy(update=dict(
                review=deepcopy(review), risk_eval=risk, cost_eval=None))
        self.memory.apply_reviews(updates, issued)
        self.usage.record("memory", "reviews", self.version, task_id=msg.task_id,
                          reviewed=len(updates), accepted=len(issued))
        return result

    def _check_fare(self, key: str, fare: Commute) -> None:
        self.memory.check_fare(key, fare, constraints=self.constraints,
                               source_version=self.snapshot.source_version, now=self.clock())

    def _cost_scope(self, ids: list[str], cost_only: bool) -> dict:
        return dict(listing_ids=ids, checks=["COST"] if cost_only else ["TRIP", "COST"],
                    fee_refs=[fee.fee_id for k in ids if k in self.reviews for fee in self.reviews[k].fees])

    def analyze(self, ids: list[str], *, cost_only: bool = False, trip_only: bool = False,
                goal: str | None = None) -> Result:
        if trip_only and cost_only:
            raise ValueError("单独查通勤和单独核费不能同时使用")
        refs = self._spec_refs(ids)
        reviews = [self.reviews[key] for key in ids if not trip_only and key in self.reviews]
        fares = {}
        if cost_only:
            for key in ids:
                if key not in self.fares:
                    raise ValueError("仅重算费用需要可复用的通勤证据")
                fare = self.fares[key]
                self._check_fare(key, fare)
                fares[fare.record_id] = fare
        refs.extend(fares)
        refs.extend(ref for review in reviews for ref in review.evidence_refs)
        inputs = self._cost_scope(ids, cost_only)
        if trip_only:
            inputs.update(checks=["TRIP"], fee_refs=[])
        msg = self._task("Analyst", goal or ("复用通勤，仅重算费用" if cost_only else "核算通勤和费用"),
                         inputs, refs)
        tools = AnalystTools(msg, self.snapshot, clock=self.clock, fares=fares, reviews=reviews)
        if fares:
            self.usage.record("memory", "reuse_commute", self.version, task_id=msg.task_id,
                              fares=len(fares))
        result = self._dispatch(msg, AnalystAgent, tools.context, tools.handlers)
        updates, used, bills = {}, {}, {}
        for item in (result.output or {}).get("assessments", []):
            key, ref = item["listing_id"], item["cost_ref"]
            if key not in ids or key in updates:
                raise ValueError("核费返回了未派发或重复的房源")
            if not ref:
                # 部分结果可能只有通勤。保留经原件校验的事实，不能据此宣称费用达标。
                trip = item["trip_ref"]
                if trip and not cost_only:
                    fare = tools.transit.fares.get(trip)
                    if (not fare or trip not in item["evidence_refs"] or trip not in result.evidence_refs
                            or item["commute_min"] != fare.commute_min):
                        raise ValueError("通勤结果缺少本房源的原始记录")
                    self._check_fare(key, fare)
                    used[key] = fare
                    updates[key] = self.rows[key].model_copy(update=dict(commutes=(fare,), cost_eval=None))
                continue
            record = tools.cost.evidence.get(ref)
            if not record or ref not in item["evidence_refs"]:
                raise ValueError("账单没有本轮费用工具原件")
            bill = record["result"]["data"]
            fare = self.fares.get(key) if cost_only else tools.transit.fares.get(item["trip_ref"])
            if not fare:
                raise ValueError("账单缺少通勤记录")
            self._check_fare(key, fare)
            review = self.reviews.get(key)
            if (bill["listing_id"] != key or bill["cost_ref"] != ref
                    or item["trip_ref"] not in (None, fare.record_id)
                    or any(item[k] != bill[k] for k in ("monthly_fen", "upfront_fen", "basis"))
                    or not set(item["evidence_refs"]) <= set(result.evidence_refs)
                    or record["review"] != (review.model_dump(mode="json") if review else None)
                    or any(k != fare.record_id or v != fare.model_dump(mode="json")
                           for k, v in record["fares"].items())):
                raise ValueError("账单、通勤或引用与工具原件不一致")
            # 保存费用工具生成的完整输入和原账单，副本与用于展示的账单互不共享。
            self.evidence[ref] = deepcopy(record)
            reviewed = (bill["basis"] == "REVIEWED" and not item["missing_fields"]
                        and not bill["missing_fields"] and key in self.reviews)
            evidence = list(dict.fromkeys([*item["evidence_refs"], fare.record_id]))
            claim = RankingClaim(state="VERIFIED" if reviewed else "PENDING", evidence_refs=evidence)
            used[key], bills[ref] = fare, deepcopy(bill)
            updates[key] = self.rows[key].model_copy(update=dict(
                bill=deepcopy(bill), commutes=(fare,), cost_eval=claim))
        self.memory.apply_assessments(updates, used, bills)
        self.usage.record("memory", "assessments", self.version, task_id=msg.task_id,
                          fares=len(used), bills=len(bills))
        return result

    def rank(self) -> dict:
        now = self.clock()
        rows = []
        for key, source in self.rows.items():
            row = RankingCandidate.model_validate(source.model_dump())
            if row.bill:
                ref = row.bill.get("cost_ref")
                original = self.evidence.get(ref, {}).get("result", {}).get("data") or {}
                if row.bill != self.bills.get(ref) or row.bill != original:
                    raise ValueError("账单明细与原始费用工具记录不一致")
                for fare in row.commutes:
                    self._check_fare(key, fare)
            if row.cost_eval and row.cost_eval.state == "VERIFIED":
                review = self.reviews.get(key)
                if not review or not review.valid_from <= now < review.expires_at:
                    row = row.model_copy(update={"cost_eval": None})
                elif not row.review or row.review["fees"] != [f.model_dump(mode="json") for f in review.fees]:
                    raise ValueError("租约收费与签发的审核不符")
            rows.append(row)
        return rank_candidates(rows, self.constraints, session_id=self.session_id,
                               constraint_version=self.version, now=now)
