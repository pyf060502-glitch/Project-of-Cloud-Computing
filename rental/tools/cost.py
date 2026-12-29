"""Analyst 的只读费用工具。宿主提供已核验的证据，模型只传引用。"""

from datetime import datetime
from typing import Callable, Iterable, Literal, Mapping, Optional
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, NonNegativeInt, model_validator

from rental.adapters.demo import DESTINATION_ALIASES, DemoSnapshot
from rental.agents import Handlers
from rental.schemas import Commute, Listing, Message, ToolCall, ToolResponse, check_payload


class Fee(BaseModel):
    """复用 Auditor 的 Fee 协议，百分比计费基数为月租。"""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    fee_id: str
    kind: str
    amount_fen: Optional[NonNegativeInt]
    rate_bps: Optional[NonNegativeInt]
    period: Literal["MONTHLY", "ONCE"]
    due_at_signing: bool
    evidence_refs: list[str]

    @model_validator(mode="after")
    def validate_fee(self):
        check_payload(self.model_dump(mode="json"), "Fee")
        if not self.kind.strip():
            raise ValueError("收费类别不能为空")
        return self


class FeeReview(BaseModel):
    """宿主按房源和有效期汇总的当前收费事实，含已确认豁免后的净应付项目。"""

    model_config = Fee.model_config
    session_id: str
    listing_id: str
    lease_id: str
    source_version: str
    valid_from: AwareDatetime
    expires_at: AwareDatetime
    evidence_refs: list[str]
    fees: list[Fee]
    complete: bool
    included_fee_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_review(self):
        if self.valid_from >= self.expires_at or not self.evidence_refs:
            raise ValueError("审核需要有效时间区间和来源证据")
        if len({fee.fee_id for fee in self.fees}) != len(self.fees):
            raise ValueError("审核内收费编号重复")
        if not set(self.included_fee_ids) <= {fee.fee_id for fee in self.fees}:
            raise ValueError("已包含项目必须来自同一份审核")
        if any(not set(f.evidence_refs) <= set(self.evidence_refs) for f in self.fees):
            raise ValueError("收费未关联审核证据")
        return self


class CostError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _sum(items: dict) -> Optional[int]:
    return None if None in items.values() else sum(items.values())


def _compare(amount: Optional[int], budget: dict, key: str) -> dict:
    limit = budget.get(key)
    margin = None
    if key not in budget:
        status = "UNKNOWN"
    elif limit is None:
        status = "UNLIMITED"
    elif amount is None:
        status = "UNKNOWN"
    else:
        margin = limit - amount
        status = "OVER" if margin < 0 else "WITHIN"
    return dict(status=status, limit_fen=limit, margin_fen=margin)


def _fee_items(row: Listing, review: Optional[FeeReview]) -> tuple:
    monthly, upfront, deferred = {}, {}, {}
    applied, seen = [], {}
    for fee in review.fees if review else ():
        kind = fee.kind.strip().casefold()
        key = (kind, fee.period)
        included = fee.fee_id in review.included_fee_ids
        terms = (fee.amount_fen, fee.rate_bps, fee.due_at_signing, included)
        if key in seen:
            if seen[key] != terms:
                raise CostError("FEE_CONFLICT", "同项收费依据冲突，需重新核验")
            continue
        seen[key] = terms
        if included:
            continue
        amount = fee.amount_fen
        if fee.rate_bps is not None and row.rent_fen is not None:
            # 非负整数逐项四舍五入到分，避免二进制浮点误差。
            amount = (row.rent_fen * fee.rate_bps + 5000) // 10000
        if kind == "broker" and fee.period == "ONCE":
            if amount != row.broker_fen or not fee.due_at_signing:
                raise CostError("FEE_CONFLICT", "条款中介费与挂牌不一致")
            continue
        if kind in {"rent", "utilities_estimate", "transit", "deposit", "prepay", "broker"}:
            raise CostError("FEE_CONFLICT", "额外费用与基础项目重名，需核实是否重复")
        applied.append(fee.fee_id)
        if fee.period == "MONTHLY":
            monthly[kind] = amount
        if fee.due_at_signing:
            upfront.setdefault(kind, []).append(amount)
        elif fee.period == "ONCE":
            deferred[kind] = amount
    signing = {k: None if None in values else sum(values) for k, values in upfront.items()}
    return monthly, signing, deferred, applied


def base_items(row: Listing) -> tuple[dict, dict]:
    """挂牌基础金额（分）。账单计算与排序复核共用，未知值保留为空。"""
    rent = row.rent_fen

    def rent_for(months):
        return None if rent is None or months is None else rent * months

    return (dict(rent=rent, utilities_estimate=row.utilities_fen),
            dict(deposit=rent_for(row.deposit_months), prepay=rent_for(row.prepay_months), broker=row.broker_fen))


def _bill(row: Listing, transit: Optional[int], review: Optional[FeeReview],
          budget: dict, days: int) -> dict:
    extra, signing, deferred, applied = _fee_items(row, review)
    monthly, upfront = base_items(row)
    monthly.update(transit=transit, **extra)
    upfront.update(signing)
    missing = [k for k in ("rent_fen", "deposit_months", "prepay_months", "broker_fen",
                           "utilities_fen") if getattr(row, k) is None]
    if transit is None:
        missing.append("travel_days.fare_fen")
    reviewed = bool(review and review.complete)
    if not reviewed:
        missing.append("fee_review")
    m, u = _sum(monthly), _sum(upfront)
    return dict(listing_id=row.listing_id, cost_ref="E-COST-" + uuid4().hex,
                formula_version="v1", basis="REVIEWED" if reviewed else "PROVISIONAL",
                monthly_fen=m, upfront_fen=u, items_fen=monthly, upfront_items_fen=upfront,
                deferred_once_fen=deferred, applied_fee_ids=applied, missing_fields=missing,
                # 已含在基础价、基础中介费或另一条同项记录中的编号也须可追溯。
                included_fee_ids=[f.fee_id for f in review.fees if f.fee_id not in applied] if review else [],
                assumptions=dict(utilities_estimated=True, days_per_month=days),
                budget=dict(monthly=_compare(m, budget, "monthly_fen"),
                            upfront=_compare(u, budget, "upfront_fen")))


class CostTools:
    """每次派发创建实例。fares 只包含当前任务获准复用或新查询的票价证据。"""

    def __init__(self, task: Message, snapshot: DemoSnapshot, *,
                 fares: Mapping[str, Commute], clock: Callable[[], datetime],
                 reviews: Iterable[FeeReview] = ()):
        if (task.type != "TASK" or task.recipient != "Analyst"
                or "COST" not in task.payload["input"]["checks"]):
            raise ValueError("需要含 COST 的 Analyst 任务")
        self.task = task.model_copy(deep=True)
        self.snapshot = snapshot
        self.clock = clock
        self.fares = dict(fares)
        self.reviews = {}
        self.evidence = {}
        allowed = task.payload["input"]
        facts = set()
        for review in reviews:
            if (review.session_id != task.session_id or review.listing_id not in allowed["listing_ids"]
                    or not set(review.evidence_refs) <= set(task.payload["evidence_refs"])):
                raise ValueError("审核超出任务证据范围")
            if review.listing_id in self.reviews:
                raise ValueError("每套房只能绑定一份当前收费审核")
            for fee in review.fees:
                if fee.fee_id in facts:
                    raise ValueError("费用编号不能跨房源复用")
                facts.add(fee.fee_id)
            self.reviews[review.listing_id] = review.model_copy(deep=True)
        if facts != set(allowed["fee_refs"]):
            raise ValueError("任务费用引用与授权事实不一致")

    @property
    def handlers(self) -> Handlers:
        return {"calculate_cost": self.calculate_cost}

    def _travel(self, row: Listing, groups: list, now: datetime) -> tuple:
        work = self.task.payload["constraints"].get("work", {})
        days = work.get("days_per_month", self.snapshot.days_per_month)
        if any(type(g["days"]) is not int for g in groups) or sum(g["days"] for g in groups) != days:
            raise CostError("INVALID_DAYS", "出行日分组须完整覆盖每月通勤天数")
        destination = work.get("destination")
        destination = DESTINATION_ALIASES.get(destination, destination)
        total, missing, used = 0, False, {}
        for group in groups:
            for direction in ("outbound", "inbound"):
                ref = group[direction + "_ref"]
                fare = self.fares.get(ref)
                if not fare or fare.listing_id != row.listing_id:
                    raise CostError("OUT_OF_SCOPE", "票价引用未授权或房源不符")
                if fare.source_version != row.source_version or fare.observed_at > now:
                    raise CostError("STALE_SOURCE", "票价证据版本或时间无效")
                if destination is None:
                    destination = fare.destination
                if fare.destination != destination or (
                    not fare.symmetric and fare.direction != direction.upper()
                ):
                    raise CostError("INVALID_ROUTE", "通勤终点或方向不匹配")
                used[ref] = fare.model_dump(mode="json")
                if fare.fare_fen is None:
                    missing = True
                else:
                    total += group["days"] * fare.fare_fen
        return (None if missing else total), days, used

    def calculate_cost(self, call: ToolCall) -> ToolResponse:
        call.check_task(self.task)
        if call.name != "calculate_cost":
            raise ValueError("工具名称不匹配")
        args = call.args
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("时钟必须带时区")
        try:
            key = args["listing_id"]
            row = self.snapshot.listings.get(key)
            if not row or key not in self.task.payload["input"]["listing_ids"]:
                raise CostError("OUT_OF_SCOPE", "房源不属于当前任务")
            if row.source_version != self.snapshot.source_version or row.observed_at > now:
                raise CostError("STALE_SOURCE", "房源版本或时间无效")
            review = self.reviews.get(key)
            if review and (review.lease_id != row.lease_id or review.source_version != row.source_version
                           or not review.valid_from <= now < review.expires_at):
                raise CostError("STALE_SOURCE", "收费审核不适用于当前租约或已过期")
            if set(args["fee_refs"]) != ({f.fee_id for f in review.fees} if review else set()):
                raise CostError("OUT_OF_SCOPE", "收费引用遗漏、越权或未核实")
            transit, days, used = self._travel(row, args["travel_days"], now)
            budget = self.task.payload["constraints"].get("budget", {})
            data = _bill(row, transit, review, budget, days)
        except CostError as exc:
            return ToolResponse(call_id=call.call_id, status="ERROR", data=None, evidence_refs=[],
                                error=dict(code=exc.code, retryable=False, message=str(exc)))
        partial = data["monthly_fen"] is None or data["upfront_fen"] is None
        response = ToolResponse(
            call_id=call.call_id, status="PARTIAL" if partial else "OK", data=data,
            evidence_refs=[data["cost_ref"]],
            error=dict(code="MISSING_DATA", retryable=False, message="部分账单缺少必要数据")
            if partial else None)
        self.evidence[data["cost_ref"]] = dict(
            call=call.model_dump(mode="json"), observed_at=now.isoformat(), fares=used,
            listing=row.model_dump(mode="json"), budget=budget.copy(),
            review=review.model_dump(mode="json") if review else None,
            result=response.model_dump(mode="json"))
        return response
