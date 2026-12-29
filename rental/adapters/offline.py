"""教学快照的确定性客户端。只提出工具调用，所有事实由三个业务角色复核。"""

from rental.adapters.demo import COMMUTE_PERIOD
from rental.agents.model import Finish, ModelRequest, ModelResponse, ToolBatch, ToolProposal
from rental.schemas import Result, Role


def _call(name, **args):
    return ToolProposal(name=name, args=args)


def _finish(summary, output=None, request=None):
    return Finish(action="finish", result=Result(
        status="COMPLETE" if output is not None else "BLOCKED",
        summary=summary, evidence_refs=[], output=output, request=request))


def _scout(req):
    scope = req.task["input"]
    move = req.task["constraints"].get("home", {}).get("move_in")
    if not move:
        return _finish("缺少入住日，无法核验在租状态")
    if not req.observations:
        return [_call("search_listings", area_ids=scope["area_ids"], source_ids=scope["source_ids"],
                      filters={}, limit=scope["limit"])]
    page = req.observations[0]["data"]
    ids = [row["listing_id"] for row in page["items"]]
    if ids and len(req.observations) == 1:
        return ([_call("get_listing", listing_id=k) for k in ids] +
                [_call("deduplicate", listing_ids=ids),
                 _call("check_availability", listing_ids=ids, move_in=move)])
    candidates = []
    for obs in req.observations:
        row = obs["data"]
        if obs["name"] == "get_listing" and row["place_id"]:
            candidates.append(dict(listing_id=row["listing_id"], place_id=row["place_id"],
                                   source_ids=[row["source_id"]], missing_fields=row["missing_fields"],
                                   evidence_refs=obs["evidence_refs"]))
    return _finish("已查本页挂牌", dict(candidates=candidates, excluded=[],
                                       searched_scopes=[page["scope_id"]],
                                       exhausted=page["next_cursor"] is None))


def _analyst(req):
    scope = req.task["input"]
    ids = scope["listing_ids"]
    if not req.observations and "TRIP" in scope["checks"]:
        destination = req.task["constraints"].get("work", {}).get("destination")
        if not destination or "lookup_commute" not in req.tools:
            return _finish("缺少工作地或需要单独的分段路线核验")
        return [_call("lookup_commute", listing_id=k, destination=destination, period=COMMUTE_PERIOD)
                for k in ids]

    # 本适配器只处理教学汇总表。非对称路线不能用一张票价记录代替双向出行。
    if "COST" in scope["checks"] and not any(o["name"] == "calculate_cost" for o in req.observations):
        fares = {row["listing_id"]: ref for ref, row in req.context["fares"].items() if row["symmetric"]}
        for obs in req.observations:
            row = obs["data"]
            if obs["name"] == "lookup_commute" and row.get("symmetric"):
                fares[row["listing_id"]] = row["record_id"]
        days = req.context["days_per_month"]
        fees = req.context["fee_refs_by_listing"]
        calls = [_call("calculate_cost", listing_id=k, fee_refs=fees.get(k, []),
                       travel_days=[dict(days=days, outbound_ref=fares[k], inbound_ref=fares[k])]
                       if days else []) for k in ids if k in fares or not days]
        if calls:
            return calls
        if not req.observations:
            return _finish("缺少已授权的往返票价依据")

    # 仅提名工具实际返回的账单，通勤和缺项由 Analyst 按原始回包重建。
    rows = []
    for obs in req.observations:
        bill = obs["data"]
        if obs["name"] == "calculate_cost" and bill.get("cost_ref"):
            fields = ("listing_id", "monthly_fen", "upfront_fen", "basis", "cost_ref", "missing_fields")
            rows.append(dict({k: bill[k] for k in fields}, evidence_refs=obs["evidence_refs"],
                             trip_ref=None, commute_min=None, distance_m=None, via_min=None))
    return _finish("按工具证据核算", {"assessments": rows})


def _auditor(req):
    ctx, scope = req.context, req.task["input"]
    if not req.observations:
        calls = []
        for key in scope["listing_ids"]:
            if key in ctx["leases"]:
                calls.append(_call("read_clauses", listing_id=key, **ctx["leases"][key]))
                calls.extend(_call("read_replies", listing_id=key, thread_id=t)
                             for t in ctx["threads"].get(key, []))
        return calls or _finish("缺少可查租约")

    reports = [o["data"]["review"] for o in req.observations if o["name"] == "check_rules"]
    if not reports:
        sources = {}
        for obs in req.observations:
            if obs["status"] != "EMPTY":
                sources.setdefault(obs["args"]["listing_id"], []).extend(obs["evidence_refs"])
        return [_call("check_rules", listing_id=k, rule_version=ctx["rule_version"],
                      evidence_refs=list(dict.fromkeys(refs))) for k, refs in sources.items() if refs]

    owners = ctx.get("claim_listings", {})
    for row in reports:
        key = row["listing_id"]
        claim = next((c for c in scope["claim_refs"] if owners.get(c) == key), None)
        if claim and row["verdict"] == "CLEAR" and row["fees"]:
            return _finish("核实新增费用", {"reviews": reports}, dict(
                action="REVISE", role="Analyst", listing_id=key,
                target_claim_id=claim, reason="租约含强制收费，复核已有账单"))
    return _finish("已核对可用租约", {"reviews": reports})


class OfflineClient:
    """无需网络或密钥，按本次任务和工具观察生成模型协议回复。"""

    def generate(self, request: ModelRequest) -> ModelResponse:
        role = {Role.SCOUT: _scout, Role.ANALYST: _analyst, Role.AUDITOR: _auditor}.get(request.role)
        action = role(request) if role else _finish("仅支持三个离线业务角色")
        if isinstance(action, list):
            if not action or not request.rounds_left or len(action) > request.calls_left:
                action = _finish("缺少可用证据或剩余调用额度不足")
            elif any(call.name not in request.tools for call in action):
                action = _finish("所需工具不可用")
            else:
                action = ToolBatch(action="tools", calls=action)
        return ModelResponse(content=action.model_dump_json(), model="offline", input_tokens=0, output_tokens=0)
