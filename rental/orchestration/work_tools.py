"""本地控制工具。复用 v1 的检索、条款、票价和费用原件校验，不执行对外操作。"""

import json
from datetime import datetime
from typing import Callable

from rental.adapters.demo import COMMUTE_PERIOD, DESTINATION_ALIASES, DemoSnapshot
from rental.adapters.offline import OfflineClient
from rental.orchestration.dispatch import Dispatcher
from rental.schemas import Commute, Constraints, RankingCandidate
from rental.tools.cost import FeeReview


def _restore(model, value):
    return model.model_validate_json(json.dumps(value, ensure_ascii=False))


class RentalTools:
    """一个工作步骤使用一份会话副本。宿主仅在验收后写回。"""

    def __init__(self, snapshot: DemoSnapshot, session_id: str, constraints: Constraints,
                 state: dict, clock: Callable[[], datetime], deadline: datetime):
        # v1 适配器只做确定性的离线取证。各角色的策略决策由外层 AgentLoop 驱动。
        self.host = Dispatcher(snapshot, constraints, OfflineClient(), session_id, clock, deadline, 64, 256)
        m = self.host.memory
        for name, model in (("rows", RankingCandidate), ("fares", Commute), ("reviews", FeeReview)):
            getattr(m, name).update({k: _restore(model, v) for k, v in state.get(name, {}).items()})
        m.evidence.update(state.get("evidence", {}))
        m.bills.update(state.get("bills", {}))
        m.revision = state.get("revision", 0)
        self.exhausted = state.get("exhausted", False)

    def snapshot(self) -> dict:
        m = self.host.memory
        data = {name: {k: row.model_dump(mode="json") for k, row in getattr(m, name).items()}
                for name in ("rows", "fares", "reviews")}
        return dict(**data, evidence=m.evidence, bills=m.bills, revision=m.revision, exhausted=self.exhausted)

    def facts(self, ids: list[str]) -> dict:
        h = self.host
        facts, _ = h.memory.decision_inputs(ids, h.version)
        for key, item in facts.items():
            row = h.rows[key]
            if row.bill and row.cost_eval:
                item.update(monthly_fen=row.bill["monthly_fen"], upfront_fen=row.bill["upfront_fen"],
                            cost_ref=row.bill["cost_ref"])
            if key in h.fares:
                h._check_fare(key, h.fares[key])
                item["trip_ref"] = h.fares[key].record_id
        return facts

    def reference(self, key: str, ref: str) -> dict:
        """按房号和证据号读取，避免从批次原件泄露其他房源的数据。"""
        h = self.host
        _, refs = h.memory.decision_inputs([key], h.version)
        if ref not in refs:
            raise ValueError("EVIDENCE_SCOPE")
        record = h.evidence[ref]
        call = record.get("call", record)
        data = record.get("result", {}).get("data") or {}
        if isinstance(data.get("items"), list):
            data = {"items": [item for item in data["items"] if item.get("listing_id") == key]}
        if data.get("listing_id", key) != key:
            raise ValueError("EVIDENCE_OWNER")
        return dict(listing_id=key, ref=ref, source=call.get("name", "lease"), data=data)

    def investigate(self, name: str, ids: list[str], *, limit: int = 8) -> dict:
        h = self.host
        if name == "verify_listings":
            if self.exhausted or type(limit) is not int or not 1 <= limit <= 8:
                raise ValueError("SEARCH_SCOPE")
            result = h.scout(limit)
            self.exhausted = bool(result.output and result.output["exhausted"])
            ids = [r["listing_id"] for r in (result.output or {}).get("candidates", [])]
        elif name == "audit_lease":
            if not ids or any(h.rows[k].review for k in ids):
                raise ValueError("ALREADY_AUDITED")
            result = h.audit(ids)
        elif name == "lookup_commute":
            if not ids or any(k in h.fares for k in ids):
                raise ValueError("REUSE_VALID_FARE")
            result = h.analyze(ids, trip_only=True, goal="仅查工作日通勤和票价")
        elif name == "calculate_cost":
            if not ids or any(k not in h.fares for k in ids):
                raise ValueError("NEED_COMMUTE")
            if any(h.rows[k].cost_eval for k in ids):
                raise ValueError("REUSE_BILL")
            result = h.analyze(ids, cost_only=True)
        else:
            raise ValueError("UNKNOWN_INVESTIGATION")
        if not result.output:
            raise ValueError("NO_VALID_RESULT")
        if name == "verify_listings":
            rows = {k: dict(rent_fen=h.rows[k].listing.rent_fen, verified=True) for k in ids}
        elif name == "audit_lease":
            rows = {k: dict(verdict=h.rows[k].review["verdict"], fees=h.rows[k].review["fees"])
                    for k in ids if h.rows[k].review}
        elif name == "lookup_commute":
            rows = {k: h.fares[k].model_dump(mode="json") for k in ids if k in h.fares}
        else:
            rows = {k: h.rows[k].bill for k in ids if h.rows[k].bill}
        return dict(ids=ids, status=result.status, evidence_refs=result.evidence_refs, rows=rows,
                    exhausted=self.exhausted)

    def verify_commute(self, key: str) -> dict:
        """独立审核只读同版模拟时段原件，不通过管家取得结论。"""
        h = self.host
        work = h.constraints.work
        dest = DESTINATION_ALIASES.get(work["destination"], work["destination"])
        fare = h.snapshot.commutes.get((key, dest, COMMUTE_PERIOD))
        if (not fare or fare.listing_id != key or fare.source_version != h.snapshot.source_version
                or fare.observed_at > h.clock() or fare.period != COMMUTE_PERIOD or fare.destination != dest):
            raise ValueError("MISSING_ROUTE")
        return dict(listing_id=key, commute_min=fare.commute_min, ref=fare.record_id, period=fare.period)
