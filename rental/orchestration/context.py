"""根据角色和本次任务投影输入。模型指令仍由相应 Agent 管理。"""

from copy import deepcopy

from rental.orchestration.memory import SessionMemory
from rental.schemas import Constraints, Message


_FIELDS = {
    "Coordinator": ("home", "budget", "work", "preferences"),
    "Scout": ("home", "budget"),
    "Analyst": ("work", "budget", "routine", "places", "amenities"),
    "Auditor": ("home",),
}


def constraints_for(role: str, constraints: Constraints) -> dict:
    """省略未设条件，同时保留用户明确表示不限的空值。"""
    return constraints.model_dump(mode="json", exclude_unset=True, include=set(_FIELDS[role]))


def coordinator_context(memory: SessionMemory, constraints: Constraints, version: int, *,
                        target: int, eligible_ids: list[str], excluded: set[str], disputed: list[str],
                        contract: str, exhaustive: bool, exhausted: bool, slot: str | None,
                        steps_left: int, tool_calls_left: int, last: dict | None) -> tuple[dict, list[str]]:
    """每轮先组装事实。不给管家预选动作、派发参数或上轮的原始模型文本。"""
    visible = [key for key, row in memory.rows.items() if key not in excluded
               and (row.review is None or (key in memory.reviews and row.cost_eval is None))]
    progress, refs = memory.decision_inputs(visible, version)
    feedback = None
    if last:
        feedback = {k: last[k] for k in ("role", "action", "status", "version")}
        feedback["listing_ids"] = [key for key in last["listing_ids"] if key in progress]
    facts = dict(constraints=constraints_for("Coordinator", constraints), version=version,
                 memory_revision=memory.revision, target=target, eligible_ids=eligible_ids,
                 seen=len(memory.rows), progress=progress, last_result=feedback,
                 fees_discovered=any(r.fees for key, r in memory.reviews.items() if key not in excluded),
                 disputed=[key for key in disputed if key in progress], contract=contract,
                 exhaustive=exhaustive, exhausted=exhausted, slot=slot,
                 steps_left=steps_left, tool_calls_left=tool_calls_left)
    return facts, refs


def _analyst(task: Message, source: dict) -> dict:
    scope = task.payload["input"]
    ids = set(scope["listing_ids"])
    refs = set(task.payload["evidence_refs"])
    result = {}
    if "COST" in scope["checks"]:
        allowed_fees = set(scope["fee_refs"])
        result["days_per_month"] = source["days_per_month"]
        result["fee_refs_by_listing"] = {
            key: [ref for ref in fees if ref in allowed_fees]
            for key, fees in source["fee_refs_by_listing"].items() if key in ids
        }
        result["fares"] = {
            ref: {key: row[key] for key in ("listing_id", "direction", "symmetric", "period")}
            for ref, row in source["fares"].items() if ref in refs and row["listing_id"] in ids
        }
    if "TRIP" in scope["checks"]:
        if "entrances" in source:
            result["entrances"] = {entry: home for entry, home in source["entrances"].items()
                                   if home in ids}
        if "work_entrance" in source:
            result["work_entrance"] = source["work_entrance"]
        if "routes" in source:
            result["routes"] = [row for row in source["routes"]
                                if row["listing_id"] in ids and row["route_ref"] in refs]
    return result


def _auditor(task: Message, source: dict) -> dict:
    scope = task.payload["input"]
    ids = set(scope["listing_ids"])
    result = {key: source[key] for key in ("rule_version", "reject_partition")}
    for field in ("threads", "scope_refs"):
        result[field] = {key: value for key, value in source[field].items() if key in ids}
    result["leases"] = {
        key: dict(lease_id=lease["lease_id"], version=lease["version"])
        for key, lease in source["leases"].items() if key in ids
    }
    result["claim_listings"] = {ref: key for ref, key in source["claim_listings"].items()
                                if key in ids and ref in scope["claim_refs"]}
    return result


def business_context(task: Message, source: dict) -> dict:
    """返回独立副本。Scout 只能通过本轮搜索得知未调查的房源。"""
    if task.type != "TASK":
        raise ValueError("需要 TASK 才能组装上下文")
    if task.recipient == "Scout":
        return {}
    if task.recipient == "Analyst":
        return deepcopy(_analyst(task, source))
    if task.recipient == "Auditor":
        return deepcopy(_auditor(task, source))
    raise ValueError("未知的业务角色")
