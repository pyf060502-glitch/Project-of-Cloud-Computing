"""A 侧离线分批精算。宿主提供去重后的完整授权范围、规格证据和签发 TASK 的回调。

只支持当前快照的对称通勤汇总和结构化租约。返回的是本次范围的快照，
不推进调度、写库或扩张授权。一个 PricingSession 仅在同一会话串行使用。
"""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from time import perf_counter, process_time
from typing import Callable, Iterable, Literal

from rental.adapters.demo import COMMUTE_PERIOD, DESTINATION_ALIASES, DemoSnapshot
from rental.agents import _bind
from rental.ranking import rank_candidates, score_ceiling, specification_checks
from rental.schemas import Constraints, Message, RankingCandidate, RankingClaim
from rental.tools.clauses import ClauseTools, OPTIONAL
from rental.tools.cost import CostTools, base_items
from rental.tools.listings import Advertisement
from rental.tools.transit import TransitTools

Issuer = Callable[[str, dict, list[str]], Message]


@dataclass(frozen=True)
class Plan:
    page_size: int = 100
    batch_size: int = 16
    max_batch: int = 64
    target: int = 10
    call_budget: int | None = None
    mode: Literal["full", "batch", "top"] = "batch"

    def __post_init__(self):
        if (any(type(n) is not int or n <= 0 for n in
                (self.page_size, self.batch_size, self.max_batch, self.target))
                or self.max_batch < self.batch_size or self.mode not in ("full", "batch", "top")
                or self.call_budget is not None and
                (type(self.call_budget) is not int or self.call_budget < 0)):
            raise ValueError("无效的分页、批次、目标或调用预算")


@dataclass(frozen=True)
class _Entry:
    dependency: tuple
    value: object
    expires: datetime
    evidence: dict


class _Budget(Exception):
    pass


class _Gap(Exception):
    pass


class PricingSession:
    def __init__(self, session_id: str, *, ttl: timedelta):
        if not session_id or ttl <= timedelta(0):
            raise ValueError("需要会话和正的证据有效期")
        self.session_id = session_id
        self.ttl = ttl
        self._cache = {}
        self._version = 0
        self._conditions = None
        self._at = None
        self._records = {}

    def evidence(self, ref: str, *, now: datetime) -> dict:
        """仅供授权宿主按引用回查最近一次执行。原文不得直接进入模型上下文。"""
        record, expires = self._records[ref]
        if not self._at <= now < expires:
            raise ValueError("证据过期")
        return deepcopy(record)

    def evaluate(self, snapshot: DemoSnapshot, scope: Iterable[tuple[Advertisement, str]],
                 constraints: Constraints, *, version: int, now: datetime, issue: Issuer,
                 plan: Plan = Plan(), required_features: Iterable[str] = (),
                 preference_weights: dict | None = None) -> dict:
        """scope 为本次授权的 (挂牌, 已核验规格引用)。版本、时间只允许前进。"""
        required = frozenset(required_features)
        conditions = (constraints.model_dump(mode="json", exclude_unset=True), required,
                      None if preference_weights is None else preference_weights.copy())
        if (now.utcoffset() is None or self._at and now < self._at or type(version) is not int
                or version < 1 or version < self._version
                or version == self._version and conditions != self._conditions):
            raise ValueError("使用了旧时钟、旧版本或未递增条件版本")
        work = constraints.work or {}
        if (constraints.routine or constraints.amenities or constraints.places
                or not work.get("destination") or "commute_limit_min" not in work
                or not constraints.budget or set(constraints.budget.model_fields_set)
                != {"monthly_fen", "upfront_fen"} or (constraints.home or {}).get("lease_months")):
            raise ValueError("需明确预算和通勤限制；分时行程、设施及租期需另行核验")
        run = _Run(self, snapshot, constraints, version, now, issue, plan, required, preference_weights)
        self._version, self._conditions, self._at = version, conditions, now
        self._records.clear()
        result = run.execute(scope)
        self._records = run.records
        return result


class _Run:
    def __init__(self, session, snapshot, constraints, version, now, issue, plan, required, weights):
        self.session, self.snapshot, self.now = session, snapshot, now
        self.c, self.issue, self.plan = constraints, issue, plan
        self.payload = constraints.model_dump(mode="json", exclude_unset=True)
        self.rank_args = dict(session_id=session.session_id, constraint_version=version, now=now,
                              required_features=required, preference_weights=weights)
        self.prefs = rank_candidates([], constraints, **self.rank_args)["preference_weights"]
        self.limits = (constraints.budget.monthly_fen, constraints.budget.upfront_fen,
                       constraints.work["commute_limit_min"])
        dest = constraints.work["destination"]
        self.dest = DESTINATION_ALIASES.get(dest, dest)
        self.days = constraints.work.get("days_per_month", snapshot.days_per_month)
        self.calls, self.hits, self.misses = Counter(), Counter(), Counter()
        self.changes, self.gaps, self.pruned, self.records = {}, {}, {}, {}
        self.until = now + session.ttl

    def task(self, role, inputs, refs=()):
        needed = 2 if role == "Auditor" else 1
        if self.plan.call_budget is not None and sum(self.calls.values()) + needed > self.plan.call_budget:
            raise _Budget
        msg = self.issue(role, deepcopy(inputs), list(refs))
        budget = msg.payload["budget_left"]
        if (msg.type != "TASK" or msg.recipient != role or msg.session_id != self.session.session_id
                or msg.constraint_version != self.rank_args["constraint_version"]
                or msg.payload["constraints"] != self.payload or msg.payload["input"] != inputs
                or set(msg.payload["evidence_refs"]) != set(refs)
                or datetime.fromisoformat(msg.at.replace("Z", "+00:00")) > self.now
                or budget["tool_calls"] < needed
                or datetime.fromisoformat(budget["deadline"].replace("Z", "+00:00")) <= self.now):
            raise ValueError("宿主授权任务与当前计算范围、时限或版本不符")
        return msg

    def invoke(self, tools, name, **args):
        if self.plan.call_budget is not None and sum(self.calls.values()) >= self.plan.call_budget:
            raise _Budget
        self.calls[name] += 1
        response = _bind(tools.task, name, tools.handlers[name])(args)
        if response.status == "ERROR":
            raise _Gap(response.error["code"])
        return response

    def cached(self, stage, key, dependency, compute):
        slot = (stage, key)
        entry = self.session._cache.get(slot)
        if entry and entry.expires > self.now and entry.dependency == dependency:
            self.hits[stage] += 1
        else:
            self.misses[stage] += 1
            self.session._cache.pop(slot, None)
            value, evidence = compute()
            entry = _Entry(dependency, value, self.until, evidence)
            self.session._cache[slot] = entry
        self.until = min(self.until, entry.expires)
        for ref, record in entry.evidence.items():
            if ref in self.records and self.records[ref][0] != record:
                raise ValueError("跨房源证据编号冲突")
            self.records[ref] = (record, self.until)
        return entry.value

    def commute(self, key):
        msg = self.task("Analyst", dict(listing_ids=[key], checks=["TRIP"], fee_refs=[]))
        tools = TransitTools(msg, self.snapshot)
        result = self.invoke(tools, "lookup_commute", listing_id=key, destination=self.dest,
                             period=COMMUTE_PERIOD)
        fare = tools.fares[result.data["record_id"]]
        if not fare.symmetric or fare.observed_at > self.now or fare.missing_fields:
            raise _Gap("往返通勤证据缺失或无效")
        return fare, tools.evidence

    def audit(self, row):
        key = row.listing_id
        inputs = dict(listing_ids=[key], document_refs=[], reply_refs=[], claim_refs=[])
        tools = ClauseTools(self.task("Auditor", inputs), self.snapshot, clock=lambda: self.now)
        read = self.invoke(tools, "read_clauses", listing_id=key, lease_id=row.lease_id)
        checked = self.invoke(tools, "check_rules", listing_id=key, rule_version="demo-v1",
                              evidence_refs=read.evidence_refs)
        report = checked.data["review"]
        review = None
        lease = self.snapshot.leases.get(key)
        if (report["verdict"] == "CLEAR" and not report["missing_fields"] and lease
                and not any(OPTIONAL.search(text) for _, text in lease.clauses)):
            review = tools.fee_review(checked.data["audit_ref"], expires_at=self.until)
        return (report, review), tools.evidence

    def price(self, key, fare, review):
        ids = [fee.fee_id for fee in review.fees] if review else []
        ref = fare.record_id
        refs = [ref, *(review.evidence_refs if review else [])]
        msg = self.task("Analyst", dict(listing_ids=[key], checks=["COST"], fee_refs=ids), refs)
        tools = CostTools(msg, self.snapshot, fares={ref: fare}, clock=lambda: self.now,
                          reviews=[review] if review else [])
        result = self.invoke(tools, "calculate_cost", listing_id=key, fee_refs=ids,
                             travel_days=[dict(days=self.days, outbound_ref=ref, inbound_ref=ref)] if self.days else [])
        return result.data, tools.evidence

    def refine(self, ad, spec_ref):
        row = ad.listing
        key = row.listing_id
        self.until = min(ad.expires, self.now + self.session.ttl)
        route = self.snapshot.commutes.get((key, self.dest, COMMUTE_PERIOD))
        fare = self.cached("trip", key, (row.source_version, row.place_id, self.dest, route),
                           lambda: self.commute(key))
        if self.plan.mode != "full" and self.limits[2] is not None and fare.commute_min > self.limits[2]:
            self.pruned[key] = ["通勤超限", fare.record_id]
            return None
        amounts = (row, fare, self.days, self.limits[:2])
        provisional = self.cached("initial", key, amounts, lambda: self.price(key, fare, None))
        if self.plan.mode != "full" and any(b["status"] == "OVER" for b in provisional["budget"].values()):
            self.pruned[key] = ["含通勤的基础费用已超限", provisional["cost_ref"]]
            return None
        lease = self.snapshot.leases.get(key)
        if not lease or not lease.clauses:
            raise _Gap("缺合同条款")
        report, review = self.cached("lease", key, (row, lease), lambda: self.audit(row))
        risk = "VERIFIED" if review else "REJECTED" if report["verdict"] == "BLOCK" else "PENDING"
        refs = report["evidence_refs"]
        if not refs:
            raise _Gap("缺合同证据")
        bill = cost = None
        if review:
            bill = self.cached("final", key, (*amounts, tuple(refs)),
                               lambda: self.price(key, fare, review))
            cost = RankingClaim(state="VERIFIED", evidence_refs=[bill["cost_ref"], fare.record_id])
            if any(provisional[k] != bill[k] for k in ("monthly_fen", "upfront_fen")):
                self.changes[key] = dict(before_fen=provisional["monthly_fen"], after_fen=bill["monthly_fen"],
                                         before_upfront=provisional["upfront_fen"], after_upfront=bill["upfront_fen"],
                                         previous_ref=provisional["cost_ref"], cost_ref=bill["cost_ref"])
        return RankingCandidate(
            session_id=self.session.session_id, constraint_version=self.rank_args["constraint_version"],
            listing=row, expires_at=self.until, spec_eval=RankingClaim(state="VERIFIED", evidence_refs=[spec_ref]),
            review=report, risk_eval=RankingClaim(state=risk, evidence_refs=refs), cost_eval=cost,
            bill=bill, commutes=(fare,))

    def prepare(self, scope):
        stream = iter(scope)
        seen, units, queue = {}, {}, []
        pages = duplicates = 0
        while page := list(islice(stream, self.plan.page_size)):
            pages += 1
            for ad, ref in page:
                row = ad.listing
                key = row.listing_id
                if (not isinstance(ref, str) or not ref.strip() or self.snapshot.listings.get(key) != row
                        or row.source_version != self.snapshot.source_version):
                    raise ValueError("缺规格证据或挂牌与授权快照不符")
                if key in seen:
                    if seen[key] != ad:
                        raise ValueError("跨页挂牌冲突")
                    duplicates += 1
                    continue
                if ad.unit in units:
                    raise ValueError("同一房屋多个挂牌须先由 Scout 核实主记录")
                units[ad.unit], seen[key] = key, ad
                if ad.expires <= self.now or row.observed_at > self.now:
                    self.gaps[key] = "挂牌过期或尚未生效"
                    continue
                monthly, signing = base_items(row)
                if any(v is not None and v < 0 for v in (*monthly.values(), *signing.values(),
                                                          row.deposit_months, row.prepay_months)):
                    self.gaps[key] = "基础金额或押付月数无效"
                    continue
                floor = sum(v or 0 for v in monthly.values())
                upfront = sum(v or 0 for v in signing.values())
                ceiling = 100
                if self.plan.mode != "full":
                    reasons, _ = specification_checks(row, self.c, self.rank_args["required_features"])
                    for amount, cap, label in zip((floor, upfront), self.limits, ("月支出", "签约费用")):
                        if cap is not None and amount > cap:
                            reasons.append(label + "下界超限")
                    if reasons:
                        self.pruned[key] = reasons + [ref]
                        continue
                    ceiling = score_ceiling(row, self.limits, self.prefs, floor)
                queue.append((-ceiling, floor, key, ad, ref))
        self.session._cache = {slot: value for slot, value in self.session._cache.items()
                               if slot[1] in seen and value.expires > self.now}
        if self.plan.mode != "full":
            queue.sort()
        return queue, pages, duplicates

    def execute(self, scope):
        start, cpu = perf_counter(), process_time()
        queue, pages, duplicates = self.prepare(scope)
        rows, batches, leaders = [], [], []
        first = None
        index, size, stop = 0, self.plan.batch_size, "EXHAUSTED"
        target = self.plan.target
        while index < len(queue):
            first_index, offset = index, len(rows)
            for _, _, key, ad, ref in queue[index:index + size]:
                try:
                    candidate = self.refine(ad, ref)
                    if candidate:
                        rows.append(candidate)
                except _Gap as exc:
                    self.gaps[key] = str(exc)
                except _Budget:
                    stop = "BUDGET"
                    break
                index += 1
            # 只合并上轮前 K 和本轮已核定项，未核定的暂算价不能占据名额。
            pool = leaders + rows[offset:]
            ranked = rank_candidates(pool, self.c, **self.rank_args)["items"][:target]
            by_id = {r.listing.listing_id: r for r in pool}
            leaders = [by_id[r["listing_id"]] for r in ranked]
            batches.append(dict(processed=index-first_index, reviewed=len(rows)-offset,
                                leaders=[r["listing_id"] for r in ranked]))
            if ranked and first is None:
                first = perf_counter() - start
            if stop == "BUDGET" or index == len(queue):
                break
            if self.plan.mode == "top" and len(ranked) == target and -queue[index][0] < ranked[-1]["score"]:
                stop = "BOUND"
                break
            if self.plan.mode != "full":
                size = min(self.plan.max_batch, size * 2) if len(ranked) < target else self.plan.batch_size
        report = rank_candidates(rows, self.c, **self.rank_args)
        hits = sum(self.hits.values())
        stats = dict(pages=pages, duplicates=duplicates, batches=batches,
                     calls=dict(self.calls), tool_calls=sum(self.calls.values()),
                     cache_hits=dict(self.hits), cache_misses=dict(self.misses),
                     hit_rate=hits / max(1, hits + sum(self.misses.values())),
                     first_result_s=first, elapsed_s=perf_counter()-start, cpu_s=process_time()-cpu,
                     cache_entries=len(self.session._cache), peak_batch=max((b["processed"] for b in batches), default=0))
        return dict(as_of=self.now.isoformat(), source_version=self.snapshot.source_version,
                    valid_until=min(t for _, t in self.records.values()).isoformat() if self.records else None,
                    stop=stop, top_complete=stop != "BUDGET", scope_exhausted=stop == "EXHAUSTED",
                    recommendations=report["items"][:target], ranking=report,
                    unprocessed=[q[2] for q in queue[index:]], changes=self.changes,
                    filtered=self.pruned, gaps=self.gaps, stats=stats)
