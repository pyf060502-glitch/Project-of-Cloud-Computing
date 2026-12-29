"""逐步派发和自动运行使用同一个状态机，允许业务证据改变下一步。"""

from collections import Counter
from copy import deepcopy
from time import monotonic

from rental.agents.coordinator import Coordinator, Job
from rental.agents.model import ModelUnavailable
from rental.orchestration.dispatch import Dispatcher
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
        self.attempted: set[tuple] = set()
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

    def _options(self) -> list[Job]:
        h = self.host
        # 暂算未核合同时绝不能进入候选。CLEAR 且零附加费也要取得正式费用依据。
        missing = tuple(k for k, row in h.rows.items() if row.review is None and k not in self.out_of_range)
        fresh = tuple(k for k in missing if h.rows[k].bill is None)
        reviewed = tuple(k for k in h.reviews if h.rows[k].cost_eval is None and k not in self.out_of_range)
        options = []
        if missing and (self.contract != "late" or not fresh):
            options.append(Job("audit", missing, "核查在租候选的租约及强制收费"))
        if fresh and self.contract != "first":
            options.append(Job("estimate", fresh, "租约未核实，先查通勤并暂算支出"))
        for action, reason, keys in (
            ("price", "已有租约，直接核算通勤和完整费用", [k for k in reviewed if k not in h.fares]),
            ("revise", "租约增加必付项，只重算受影响的费用",
             [k for k in reviewed if k in h.fares and h.reviews[k].fees]),
            ("confirm_cost", "确认无新增费用，沿用原票价核定账单",
             [k for k in reviewed if k in h.fares and not h.reviews[k].fees]),
        ):
            if keys:
                options.append(Job(action, tuple(keys), reason))
        # 优先结清本批证据，只有仍不足才取下一批。排除已看过的房源。
        enough = len(self.ranking["items"]) >= self.count
        if not options and not self.exhausted and (not enough or self.exhaustive):
            reason = "查完剩余范围，比较更优房源" if enough else "合格数量不足，按原条件补搜"
            options.append(Job("search", (), reason if h.rows else "查询首批在租候选"))
        return options

    def _stop(self, status: str, reason: str) -> None:
        self.status, self.reason = status, reason

    def _execute(self, job: Job) -> Result:
        h = self.host
        if job.action == "search":
            result = h.scout(self.page_size)
            if result.output:
                self.exhausted = result.output["exhausted"]
                for row in result.output["excluded"]:
                    if "place_id" in row["reason"]:
                        self.gaps.add("place_id")
            return result
        if job.action == "audit":
            return h.audit(list(job.ids))
        return h.analyze(list(job.ids), cost_only=job.action in {"revise", "confirm_cost"})

    def step(self) -> None:
        if self.status != "RUNNING":
            return
        h = self.host
        left = (h.deadline - h.clock()).total_seconds()
        if left <= 0:
            self._stop("BLOCKED", "超过执行期限")
            return
        options = self._options()
        eligible = [row["listing_id"] for row in self.ranking["items"]]
        if not options:
            if len(eligible) >= self.count:
                self._stop("COMPLETE", "已达到目标数量，按已核验候选排序")
            elif self.gaps or self.ranking["pending"]:
                self._stop("PARTIAL", "缺少有效证据，需补充资料")
            else:
                self._stop("PARTIAL", "当前授权范围已查尽，合格数量不足")
            return
        remaining = h.max_tools - len(h.calls)
        turns = len(self.trace) + h.idle_turns
        if turns >= h.max_steps or remaining <= 0:
            self._stop("BLOCKED", "派发或工具额度已耗尽")
            return
        if self.strategy == "round_robin":
            role = ROTATION[turns % len(ROTATION)]
            options = [j for j in options if j.role == role]
            if not options:
                self.events.append(dict(after=len(self.trace), kind="IDLE", role=role, turn=turns+1))
                h.idle_turns += 1
                return
        facts = dict(target=self.count, eligible_ids=eligible, seen=len(h.rows),
                     fees_discovered=any(r.fees for r in h.reviews.values()),
                     disputed=[k for k, d in self.disputes.items() if d["status"] == "PENDING"],
                     constraints=h.constraints.model_dump(mode="json", exclude_unset=True),
                     steps_left=h.max_steps-turns, tool_calls_left=remaining)
        try:
            job = h.plan(self.coordinator, options, facts, self.page_size)
            identity = (job.action, job.ids if job.ids else tuple(h.rows))
            if identity in self.attempted:
                self._stop("BLOCKED", "没有新证据，停止重复派发")
                return
            self.attempted.add(identity)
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
                                   reason=job.reason, listing_ids=list(job.ids), status=result.status,
                                   task_id=msg.task_id, message_id=msg.message_id, reply_to=reply.reply_to,
                                   tools=[c.name for c in h.calls[start:]], changes=changes,
                                   evidence_refs=result.evidence_refs))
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

    def _index(self) -> dict:
        """持久化可反查的来源和数字，排除模型原文、广告文本与联系方式。"""
        index = {}
        for ref, entry in self.host.evidence.items():
            call = entry.get("call", {})
            args = call.get("args", {})
            item = dict(tool=call.get("name"), task_id=call.get("task_id"),
                        call_id=call.get("call_id"), version=call.get("constraint_version"),
                        listing_id=args.get("listing_id", entry.get("listing_id")))
            if ref in self.host.bills:
                bill = self.host.bills[ref]
                item.update({k: bill[k] for k in ("basis", "items_fen", "upfront_items_fen",
                                                  "monthly_fen", "upfront_fen", "applied_fee_ids")})
            elif call.get("name") == "lookup_commute":
                data = entry["result"]["data"]
                item.update({k: data.get(k) for k in ("destination", "commute_min", "fare_fen")})
            elif call.get("name") == "read_clauses":
                item["lease_id"] = args.get("lease_id")
            index[ref] = item
        return index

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
                    trace=self.trace, evidence_index=self._index(),
                    metrics=stats, ranking=self.ranking,
                    recommendations=self.ranking["items"][:self.count] if self.status != "BLOCKED" else []))
