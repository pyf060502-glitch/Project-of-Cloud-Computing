"""会话内工作记忆。保存工具原件，按已核对的候选选择可复用事实。"""

from copy import deepcopy
from datetime import datetime
from typing import Iterable

from rental.adapters.demo import COMMUTE_PERIOD, DESTINATION_ALIASES
from rental.schemas import Commute, Constraints, RankingCandidate, ToolCall, ToolResponse
from rental.tools.cost import FeeReview


class SessionMemory:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.revision = 0
        self.rows: dict[str, RankingCandidate] = {}
        self.bills: dict[str, dict] = {}
        self.fares: dict[str, Commute] = {}
        self.reviews: dict[str, FeeReview] = {}
        self.evidence: dict[str, dict] = {}

    def add_candidates(self, additions: dict[str, RankingCandidate]) -> None:
        if self.rows.keys() & additions.keys():
            raise ValueError("补搜不能覆盖已有调查")
        self.rows.update(additions)
        self.revision += 1

    def apply_reviews(self, updates: dict[str, RankingCandidate], issued: dict[str, FeeReview]) -> None:
        # 复核后即使没有新增收费，也要让旧账单失去推荐资格。旧票价仍可复核后使用。
        for key in updates:
            self.reviews.pop(key, None)
        self.reviews.update(issued)
        self.rows.update(updates)
        self.revision += 1

    def apply_assessments(self, updates: dict[str, RankingCandidate], fares: dict[str, Commute],
                          bills: dict[str, dict]) -> None:
        self.bills.update(bills)
        self.fares.update(fares)
        self.rows.update(updates)
        self.revision += 1

    def observe(self, call: ToolCall, response: ToolResponse) -> None:
        """原件可追溯，只有业务校验通过的结果才进入 rows、fares 和 reviews。"""
        if call.session_id != self.session_id:
            raise ValueError("工具记录不属于当前会话")
        response.check_call(call)
        record = dict(call=call.model_dump(mode="json"), result=response.model_dump(mode="json"))
        for ref in response.evidence_refs:
            # 核验报告会再次引用原始条款，保留第一次产生证据的工具记录。
            self.evidence.setdefault(ref, record)
        if call.name == "check_rules" and response.data and response.data.get("audit_ref"):
            self.evidence[response.data["audit_ref"]] = record

    def candidates(self, ids: Iterable[str], version: int) -> list[RankingCandidate]:
        keys = list(ids)
        if not keys or len(keys) != len(set(keys)) or not set(keys) <= self.rows.keys():
            raise ValueError("只能派发已登记且不重复的候选房源")
        rows = [self.rows[key] for key in keys]
        if any(row.session_id != self.session_id or row.constraint_version != version
               or row.listing.listing_id != key for key, row in zip(keys, rows)):
            raise ValueError("候选房源不属于当前会话、条件版本或房号")
        return rows

    def decision_inputs(self, ids: Iterable[str], version: int) -> tuple[dict[str, dict], list[str]]:
        """只取待决房源的进度和依据编号，避免把上一批结果带进补搜。"""
        keys = list(dict.fromkeys(ids))
        if not keys:
            return {}, []
        result = {}
        refs = []
        for row in self.candidates(keys, version):
            key = row.listing.listing_id
            fare = self.fares.get(key)
            result[key] = dict(commute_known=fare is not None,
                               commute_min=fare.commute_min if fare else None,
                               provisional_monthly_fen=(row.bill["monthly_fen"] if row.bill and
                                                        row.bill["basis"] == "PROVISIONAL" else None),
                               reviewed=row.review is not None,
                               has_fees=bool(key in self.reviews and self.reviews[key].fees),
                               cost_checked=key in self.reviews and row.cost_eval is not None,
                               cost=row.cost_eval.state if row.cost_eval else "UNKNOWN",
                               risk=row.risk_eval.state if row.risk_eval else "UNKNOWN")
            current = [ref for claim in (row.spec_eval, row.risk_eval, row.cost_eval)
                       if claim for ref in claim.evidence_refs]
            if key in self.fares:
                current.append(self.fares[key].record_id)
            self.sources(current, version, [key])
            refs.extend(current)
        return result, list(dict.fromkeys(refs))

    def sources(self, refs: Iterable[str], version: int, ids: Iterable[str] = ()) -> list[str]:
        """按输入引用寻找前置任务，保留首次引用顺序。旧事实可经重新核验复用。"""
        result = {}
        scope = set(ids)
        for ref in refs:
            entry = self.evidence.get(ref)
            if not entry:
                raise ValueError("任务引用了未登记证据")
            call = entry.get("call", entry)
            if (call.get("session_id") != self.session_id
                    or not 1 <= call["constraint_version"] <= version):
                raise ValueError("证据不属于当前会话或来自未来版本")
            args = call.get("args", {})
            owner = args.get("listing_id", entry.get("listing_id"))
            if scope and ((owner and owner not in scope)
                          or (args.get("listing_ids") and scope.isdisjoint(args["listing_ids"]))):
                raise ValueError("任务引用了范围外房源的证据")
            result[call["task_id"]] = None
        return list(result)

    def check_fare(self, key: str, fare: Commute, *, constraints: Constraints,
                   source_version: str, now: datetime) -> None:
        work = constraints.work or {}
        dest = work.get("destination")
        record = self.evidence.get(fare.record_id, {})
        call = record.get("call", {})
        if (fare.listing_id != key or fare.destination != DESTINATION_ALIASES.get(dest, dest)
                or fare.source_version != source_version or fare.observed_at > now
                or fare.period != COMMUTE_PERIOD or not fare.symmetric
                or call.get("session_id") != self.session_id or call.get("name") != "lookup_commute"
                or call.get("args", {}).get("listing_id") != key
                or record.get("result", {}).get("data") != fare.model_dump(mode="json")):
            raise ValueError("通勤证据与当前房源、工作地或快照不符")

    def evidence_index(self) -> dict:
        """持久化可反查的来源和数字，排除模型原文、广告文本与联系方式。"""
        index = {}
        for ref, entry in self.evidence.items():
            call = entry.get("call", entry)
            args = call.get("args", {})
            item = dict(tool=call.get("name"), task_id=call.get("task_id"),
                        call_id=call.get("call_id"), version=call.get("constraint_version"),
                        listing_id=args.get("listing_id", entry.get("listing_id")))
            if ref in self.bills:
                bill = self.bills[ref]
                item.update({k: bill[k] for k in ("basis", "items_fen", "upfront_items_fen",
                                                  "monthly_fen", "upfront_fen", "applied_fee_ids")})
            elif call.get("name") == "lookup_commute":
                data = entry["result"]["data"]
                item.update({k: data.get(k) for k in ("destination", "commute_min", "fare_fen")})
            elif call.get("name") == "read_clauses":
                item["lease_id"] = args.get("lease_id")
            index[ref] = item
        return deepcopy(index)
