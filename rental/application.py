"""教学找房入口。任何模型模式都只绑定离线业务工具。"""

from dataclasses import replace
from datetime import timedelta
from time import monotonic
from types import MappingProxyType
from uuid import uuid4

from rental.adapters.demo import DemoSnapshot, load_snapshot
from rental.adapters.model_client import ChatClient
from rental.adapters.offline import OfflineClient
from rental.agents.coordinator import Coordinator
from rental.orchestration.dispatch import Dispatcher
from rental.orchestration.engine import Harness
from rental.requirements import parse_query
from rental.schemas import Constraints

EXAMPLE = "我在中关村上班，通勤最多45分钟，月总预算3200元，签约最多1万元，找两套"


def demo_data(raw: bool) -> DemoSnapshot:
    snapshot = load_snapshot()
    if raw:
        return snapshot
    # 独立副本只补演示标识，不产生坐标、分段路线或任何真实地图证据。
    rows = {}
    for key, row in snapshot.listings.items():
        rows[key] = row.model_copy(update=dict(
            place_id=row.place_id or f"SIM-{key}",
            missing_fields=tuple(f for f in row.missing_fields if f != "place_id")))
    return replace(snapshot, listings=MappingProxyType(rows))


def create_harness(query: str = EXAMPLE, *, contract: str = "auto", raw: bool = False,
                   live: bool = False, max_steps: int = 20, max_tools: int = 60,
                   page_size: int = 5, seconds: int = 240, exhaustive: bool = False,
                   strategy: str = "dynamic") -> Harness:
    fields = parse_query(query)
    if "monthly" not in fields or "destination" not in fields:
        raise ValueError("请提供工作地（中关村或望京）和包含水电、交通的月总支出上限。")
    if min(max_steps, max_tools, seconds) < 0:
        raise ValueError("执行预算不能为负数")
    constraints = Constraints(
        home=dict(rental_type="整租", bedrooms=1, private_bath=True, move_in="2027-02-01"),
        work=dict(destination=fields["destination"], days_per_month=22,
                  commute_limit_min=fields.get("commute", 45)),
        budget=dict(monthly_fen=fields["monthly"] * 100, upfront_fen=fields.get("upfront", 10000) * 100),
        preferences=["kitchen", "lift"])
    snapshot = demo_data(raw)
    origin = max(row.observed_at for row in snapshot.listings.values()) + timedelta(minutes=1)
    start = monotonic()

    def clock():
        return origin + timedelta(seconds=monotonic()-start)

    model = ChatClient.from_env() if live else None
    host = Dispatcher(snapshot, constraints, model or OfflineClient(), uuid4().hex, clock,
                      origin + timedelta(seconds=seconds), max_steps, max_tools)
    return Harness(host, Coordinator(model), fields.get("count", 2), strategy=strategy,
                   contract=contract, page_size=page_size, exhaustive=exhaustive, simulated_places=not raw)
