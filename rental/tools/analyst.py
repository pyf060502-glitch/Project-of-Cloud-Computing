"""按派发绑定 Analyst 的七个只读工具，模型只能传引用。"""

from datetime import datetime
from typing import Callable, Iterable, Mapping, Optional
from uuid import uuid4

from rental.adapters.demo import DemoSnapshot
from rental.agents import Handlers
from rental.schemas import Commute, Message, Record, ToolCall, ToolResponse
from rental.tools.cost import CostTools, FeeReview
from rental.tools.listings import QueryError, listing_detail
from rental.tools.transit import TransitTools, TripError


class AnalystTools:
    def __init__(self, task: Message, snapshot: DemoSnapshot, *, clock: Callable[[], datetime],
                 fares: Optional[Mapping[str, Commute]] = None, reviews: Iterable[FeeReview] = (),
                 network: Optional[dict] = None, previous: Optional[TransitTools] = None):
        if task.type != "TASK" or task.recipient != "Analyst":
            raise ValueError("需要 Analyst TASK")
        self.task = task.model_copy(deep=True)
        self.snapshot, self.clock = snapshot, clock
        scope = task.payload["input"]
        checks = scope["checks"]
        self.transit = TransitTools(task, snapshot, network=network, clock=clock) if "TRIP" in checks else None
        self.cost = None
        self.evidence = {}
        self.context: Record = {}
        if self.transit:
            if "expires_at" in self.transit.network:
                self.context["network_expires_at"] = self.transit.network["expires_at"]
            if self.transit.homes:
                self.context["entrances"] = {k: v for k, v in self.transit.homes.items()
                                             if k in self.transit.places}
                if self.transit.work in self.transit.places:
                    self.context["work_entrance"] = self.transit.work
            if previous:
                self.context["routes"] = self.transit.resume_routes(previous)
        if "COST" in checks:
            approved = dict(fares or {})
            if any(ref not in task.payload["evidence_refs"] or fare.listing_id not in scope["listing_ids"]
                   for ref, fare in approved.items()):
                raise ValueError("复用票价必须已获本次任务授权")
            self.cost = CostTools(task, snapshot, clock=clock, fares=approved, reviews=reviews)
            self.context.update(
                days_per_month=task.payload["constraints"].get("work", {}).get(
                    "days_per_month", snapshot.days_per_month),
                fares={ref: dict(listing_id=f.listing_id, direction=f.direction,
                                 symmetric=f.symmetric, period=f.period) for ref, f in approved.items()},
                fee_refs_by_listing={k: [f.fee_id for f in review.fees]
                                     for k, review in self.cost.reviews.items()})

    @property
    def handlers(self) -> Handlers:
        names = {"get_listing"}
        if self.transit:
            names.update(self.transit.handlers)
        if self.cost:
            names.update(self.cost.handlers)
        return dict.fromkeys(names, self.handle)

    def _listing(self, call):
        row = self.snapshot.listings.get(call.args["listing_id"])
        if not row or row.source_version != self.snapshot.source_version:
            raise ValueError("挂牌不存在或版本无效")
        try:
            data = listing_detail(row, call.args, self.clock())
        except QueryError as exc:
            raise ValueError("挂牌已失效或字段不可用") from exc
        return ToolResponse(call_id=call.call_id, data=data, status="OK",
                            evidence_refs=["E-" + uuid4().hex], error=None)

    def _bill(self, call):
        # CostTools 初始化会复制票价表，须在执行账单前接入本次新查的票价。
        if self.transit:
            if any(ref in self.transit._routes for day in call.args["travel_days"]
                   for ref in (day["outbound_ref"], day["inbound_ref"])):
                self.transit.ensure_current()
            self.cost.fares.update(self.transit.fares)
        response = self.cost.calculate_cost(call)
        if response.status == "ERROR":
            return response
        bill = response.data
        record = self.cost.evidence[bill["cost_ref"]]
        used, review = record["fares"], record["review"]
        extra = dict(fare_refs=list(used), review_refs=review["evidence_refs"] if review else [],
                     review_expires_at=review["expires_at"] if review else None)
        if len(used) == 1 and "TRIP" not in self.task.payload["input"]["checks"]:
            ref, fare = next(iter(used.items()))
            if fare["symmetric"] and not self.task.payload["constraints"].get("routine"):
                extra["reused_commute"] = dict(record_id=ref, commute_min=fare["commute_min"])
        return response.model_copy(update={"data": dict(bill, **extra)})

    def handle(self, call: ToolCall) -> ToolResponse:
        call.check_task(self.task)
        key = call.args.get("listing_id")
        if key and key not in self.task.payload["input"]["listing_ids"]:
            raise ValueError("房源未授权")
        if call.name == "get_listing":
            response = self._listing(call)
        elif call.name == "calculate_cost" and self.cost:
            try:
                response = self._bill(call)
            except TripError as exc:
                return ToolResponse(call_id=call.call_id, status="ERROR", data=None, evidence_refs=[],
                                    error=dict(code=exc.code, retryable=False, message=str(exc)))
        elif self.transit and call.name in self.transit.handlers:
            response = self.transit.handle(call)
            if call.name == "route":
                key = self.transit.homes.get(call.args["origin"]) or self.transit.homes.get(
                    call.args["destination"])
        else:
            raise ValueError("检查项未授权")
        # 缺资料和冲突有独立的调查记录，权限或版本失败则保持 ERROR 并停止。
        if response.status == "ERROR" and response.error["code"] in {
                "MISSING_DATA", "MISSING_PATH", "FEE_CONFLICT"}:
            response = ToolResponse(call_id=call.call_id, status="PARTIAL",
                                    data=dict(listing_id=key, gap=response.error["code"]),
                                    evidence_refs=["E-" + uuid4().hex], error=response.error)
        record = dict(call=call.model_dump(mode="json"), result=response.model_dump(mode="json"))
        for ref in response.evidence_refs:
            self.evidence[ref] = record
        return response
