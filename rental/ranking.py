"""按 docs/05 先筛选，再对合格房源评分。只读取宿主已登记的证据，不执行预约。"""

from datetime import date, datetime
from fractions import Fraction
from typing import Callable, Iterable, Mapping, Optional
from uuid import uuid4

from rental.adapters.demo import DESTINATION_ALIASES
from rental.agents import Handlers
from rental.schemas import Constraints, Message, RankingCandidate, ToolCall, ToolResponse
from rental.tools.cost import base_items

SCORE_VERSION = "v1"
FEATURES = {"kitchen": 15, "lift": 10}
BLOCKING = {"R01", "R02", "R03", "R06"}
RISK_REASONS = {"R01": "隔断房不符合要求", "R02": "转租缺少书面授权",
                "R03": "强制办理租金贷款", "R06": "看房前强制收取不可退费用"}
LABELS = {"kitchen": "厨房", "lift": "电梯", "private_bath": "独卫",
          "rental_type": "出租类型", "bedrooms": "卧室数量"}


def _display(score: Fraction) -> float:
    # 只在展示时四舍五入。排序使用原始有理数。
    return int(score * 100 + Fraction(1, 2)) / 100


def _known(value: Optional[str]) -> bool:
    return bool(value and value.strip() not in ("", "待核实", "未知"))


def _score(listing, result, limits, preferences, facilities):
    spec = listing.spec
    monthly, _, commute = limits
    points = {}
    maximum = 15
    if monthly is not None:
        points["monthly"] = 30 * min(Fraction(monthly - result["monthly_fen"], 50000), 1)
        maximum += 30
    if commute is not None:
        points["commute"] = min(commute - result["commute_min"], 30)
        maximum += 30
    met = []
    for name in sorted(preferences):
        if name in FEATURES:
            ok = getattr(spec, name) and name not in listing.missing_fields
        else:
            ok = facilities.get(name) == "USABLE"
        if ok:
            met.append(name)
    if preferences:
        points["preferences"] = Fraction(25 * sum(preferences[k] for k in met), sum(preferences.values()))
        maximum += 25
    fields = dict(sunlight=spec.sunlight, soundproofing=spec.soundproofing,
                  utility_type=listing.utility_type)
    gaps = [name for name, value in fields.items()
            if not _known(value) or name in listing.missing_fields]
    points["completeness"] = 5 * (3 - len(gaps))
    scaled = {k: v * Fraction(100, maximum) for k, v in points.items()}
    total = sum(scaled.values())
    result.update(score=_display(total), components={k: _display(v) for k, v in scaled.items()},
                  score_version=SCORE_VERSION, matched_preferences=met,
                  unmet_preferences=sorted(set(preferences) - set(met)), inspection_fields=gaps)
    return total


def score_ceiling(listing, limits: tuple, preferences: dict, monthly_floor: int) -> float:
    """非负通勤和加费下的保守分数上界。展示分相同时仍须精算。"""
    optimistic = dict(monthly_fen=monthly_floor, commute_min=0)
    possible = dict.fromkeys(preferences, "USABLE")
    return _display(_score(listing, optimistic, limits, preferences, possible))


def _matches_routine(trip, routine):
    """兼容已由宿主核验的摘要。提供原始路线时复核时间、方式和用时。"""
    if "routes" not in trip:
        return True
    try:
        routes = trip["routes"]
        for name, field in (("direct", "commute_min"), ("via", "via_min")):
            if name == "via" and name not in routes and trip.get(field) is None:
                continue
            route = routes[name]
            if (trip["destination"] not in (route["origin"], route["destination"])
                    or route["source_version"] != trip["source_version"]
                    or route["duration_min"] != trip[field] or not route["legs"]
                    or datetime.fromisoformat(route["depart_at"].replace("Z", "+00:00"))
                    != datetime.fromisoformat(routine["depart_at"].replace("Z", "+00:00"))
                    or any(l["mode"] not in routine["modes"] for l in route["legs"])):
                return False
        return True
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _travel(candidate, constraints, rejected, pending):
    work = constraints.work or {}
    dest = work.get("destination")
    dest = DESTINATION_ALIASES.get(dest, dest)
    scope = (constraints.routine or {}).get("limit_scope", "DIRECT")
    durations, facilities = [], {}
    if not dest:
        pending.append("缺少通勤目的地")
    if not candidate.trips and constraints.routine:
        pending.append("分时出行需要分段路线核验")
    if candidate.commutes and not any(c.symmetric for c in candidate.commutes):
        if not {"OUTBOUND", "INBOUND"} <= {c.direction for c in candidate.commutes}:
            pending.append("非对称通勤缺少去程或返程证据")
    for row in candidate.commutes:
        if row.destination != dest or row.missing_fields:
            pending.append("通勤目的地不匹配或缺少用时、票价")
        elif not constraints.routine:
            durations.append(row.commute_min)
    for trip in candidate.trips:
        if (trip.get("destination") != dest or trip.get("listing_id") != candidate.listing.listing_id
                or trip.get("source_version") != candidate.listing.source_version):
            pending.append("分段路线与目的地、房源或快照不匹配")
            continue
        if constraints.routine and not _matches_routine(trip, constraints.routine):
            pending.append("分段时间、方式或用时与当前作息不符")
            continue
        if trip.get("state") == "UNUSABLE":
            rejected.append("指定行程不可行：" + "、".join(trip.get("conflicts", [])))
        elif trip.get("state") != "USABLE":
            pending.append("经停时间口径或出行证据待核实")
        if not trip.get("trip_ref") or trip.get("missing_fields"):
            pending.append("分段行程缺少依据")
        minutes = trip.get("via_min" if scope == "WITH_STOP" else "commute_min")
        if type(minutes) is not int or minutes < 0:
            pending.append("缺少受限行程用时")
        else:
            durations.append(minutes)
        for item in trip.get("amenities", []):
            for need in constraints.amenities or []:
                name = need["category"]
                if item["category"] == name and item["stay_min"] >= need["stay_min"]:
                    if facilities.get(name) != "USABLE":
                        facilities[name] = item["state"]
    for need in constraints.amenities or []:
        name = need["category"]
        if need["required"] and facilities.get(name) != "USABLE":
            if facilities.get(name) == "UNUSABLE":
                rejected.append(f"必要配套不可用：{name}")
            else:
                pending.append(f"必要配套待核实：{name}")
    if not durations:
        pending.append("缺少有效通勤时间")
    return max(durations, default=None), facilities


def _consistent_bill(bill, row, fee_ids, days):
    """宿主传入的账单是开放字典。缺项、金额矛盾或引用异常时只允许待核实。"""
    assumptions = bill.get("assumptions")
    if not isinstance(assumptions, dict) or (days is not None and assumptions.get("days_per_month") != days):
        return False
    charged = []
    for field in ("applied_fee_ids", "included_fee_ids"):
        ids = bill.get(field, [])
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return False
        charged.extend(ids)
    if set(charged) != fee_ids or len(charged) != len(fee_ids):
        return False
    monthly, signing = base_items(row)
    if None in monthly.values() or None in signing.values():
        return False
    for field, total, base in (("items_fen", "monthly_fen", monthly),
                               ("upfront_items_fen", "upfront_fen", signing)):
        items = bill.get(field)
        if (not isinstance(items, dict) or any(type(v) is not int or v < 0 for v in items.values())
                or any(items.get(k) != v for k, v in base.items())
                or type(bill.get(total)) is not int or sum(items.values()) != bill[total]):
            return False
    return "transit" in bill["items_fen"]


def specification_checks(row, constraints, required):
    """预筛和最终复核共用。缺项不等同于违反硬条件。"""
    rejected, pending = [], []
    if row.state == "UNAVAILABLE":
        rejected.append("房源已下架")
    elif row.state != "AVAILABLE" or "availability" in row.missing_fields:
        pending.append("在租状态待核实")
    home = constraints.home or {}
    checks = {k: home[k] for k in ("rental_type", "bedrooms", "private_bath") if k in home}
    checks.update({k: True for k in sorted(required)})
    for k, expected in checks.items():
        actual = getattr(row.spec, k)
        if actual is None or k in row.missing_fields:
            pending.append(f"规格缺失：{LABELS[k]}")
        elif actual != expected:
            rejected.append(f"{LABELS[k]}不符（要求 {expected}，实际 {actual}）")
    if "move_in" in home:
        if row.available_from is None:
            pending.append("可入住日未知")
        elif row.available_from > date.fromisoformat(home["move_in"]):
            rejected.append(f"最早入住日 {row.available_from} 晚于要求 {home['move_in']}")
    return rejected, pending


def _evaluate(candidate, constraints, required):
    row = candidate.listing
    rejected, pending, refs = [], [], []
    for field, label in (("spec_eval", "规格"), ("cost_eval", "生活费用"), ("risk_eval", "租约")):
        claim = getattr(candidate, field)
        if claim:
            refs.extend(claim.evidence_refs)
        if claim is None:
            pending.append(label + "未核验")
        elif claim.state == "PENDING":
            pending.append(claim.reason or label + "待核实")
        elif claim.state == "REJECTED":
            rejected.append(claim.reason or label + "未通过")
    if candidate.canonical_id and candidate.canonical_id != row.listing_id:
        rejected.append("重复挂牌，主记录为 " + candidate.canonical_id)
    spec_reasons, spec_gaps = specification_checks(row, constraints, required)
    rejected.extend(spec_reasons)
    pending.extend(spec_gaps)
    home = constraints.home or {}
    if "lease_months" in home and candidate.lease_months != home["lease_months"]:
        if candidate.lease_months is None:
            pending.append("租期未核实")
        else:
            rejected.append("租期不匹配")

    review, bill = candidate.review or {}, candidate.bill or {}
    rules = review.get("rule_ids", [])
    if review.get("verdict") == "BLOCK" or BLOCKING.intersection(rules):
        rejected.extend([f"{rule} {RISK_REASONS[rule]}" for rule in rules if rule in BLOCKING]
                        or ["租约核验未通过"])
    elif review.get("verdict") != "CLEAR" or review.get("missing_fields"):
        pending.append("租约材料不完整")
    refs.extend(review.get("evidence_refs", []))
    if (candidate.risk_eval and not set(review.get("evidence_refs", []))
            <= set(candidate.risk_eval.evidence_refs)):
        pending.append("租约判断与原文证据不匹配")
    fee_ids = {f["fee_id"] for f in review.get("fees", [])}
    cost_refs = set(candidate.cost_eval.evidence_refs) if candidate.cost_eval else set()
    days = (constraints.work or {}).get("days_per_month")
    current = (bill.get("basis") == "REVIEWED" and isinstance(bill.get("cost_ref"), str)
               and bill["cost_ref"] in cost_refs and bill.get("missing_fields") == []
               and _consistent_bill(bill, row, fee_ids, days)
               and all(c.record_id in cost_refs for c in candidate.commutes)
               and all(isinstance(t.get("trip_ref"), str) and t["trip_ref"] in cost_refs
                       for t in candidate.trips))
    if not current:
        pending.append("账单未审完、资料缺失或需按当前费用重算")
    else:
        refs.append(bill["cost_ref"])
    duration, amenities = _travel(candidate, constraints, rejected, pending)
    refs.extend(c.record_id for c in candidate.commutes)
    refs.extend(t["trip_ref"] for t in candidate.trips if t.get("trip_ref"))
    budget = constraints.budget.model_dump(exclude_unset=True) if constraints.budget else {}
    work = constraints.work or {}
    limits = (budget.get("monthly_fen"), budget.get("upfront_fen"), work.get("commute_limit_min"))
    amounts = {}
    for key, label, cap in zip(("monthly_fen", "upfront_fen"), ("月总", "签约支出"), limits):
        amount = bill.get(key) if current else None
        if key not in budget:
            pending.append(label + "上限未明确")
        if type(amount) is not int or amount < 0:
            pending.append(label + "金额未核实")
            amount = None
        elif cap is not None and amount > cap:
            yuan, fen = divmod(amount - cap, 100)
            rejected.append(f"{label}超出上限 {yuan}.{fen:02d} 元")
        amounts[key] = amount
    if "commute_limit_min" not in work:
        pending.append("通勤上限未明确")
    elif duration is not None and limits[2] is not None and duration > limits[2]:
        rejected.append(f"通勤超出上限 {duration - limits[2]} 分钟")

    result = dict(listing_id=row.listing_id, name=row.name, **amounts, commute_min=duration,
                  source_version=row.source_version,
                  rule_ids=rules, reasons=rejected, pending_reasons=list(dict.fromkeys(pending)),
                  evidence_refs=list(dict.fromkeys(refs)))
    return result, limits, amenities


def rank_candidates(candidates: Iterable[RankingCandidate], constraints: Constraints, *,
                    session_id: str, constraint_version: int, now: datetime,
                    required_features: Iterable[str] = (),
                    preference_weights: Optional[Mapping[str, int]] = None) -> dict:
    """按同一会话、条件版本和评估时刻排序。未决项及明确排除项不计分。"""
    if now.utcoffset() is None:
        raise ValueError("评估时刻必须带时区")
    required = set(required_features)
    if not required <= FEATURES.keys():
        raise ValueError("硬性设施仅支持 kitchen 和 lift")
    wanted = set(constraints.preferences or []) - required
    soft = {a["category"] for a in constraints.amenities or [] if not a["required"]}
    if wanted - FEATURES.keys() - soft:
        raise ValueError("存在不支持的偏好")
    prefs = {k: FEATURES.get(k, 1) for k in sorted(wanted | soft)}
    if preference_weights is not None:
        if set(preference_weights) != set(prefs) or any(
            type(v) is not int or v <= 0 for v in preference_weights.values()
        ):
            raise ValueError("每个软偏好都需要正整数权重")
        prefs = dict(preference_weights)
    elif soft and len(prefs) > 1:
        raise ValueError("配套与其他偏好共用 25 分，需提供用户确认的权重")

    accepted, excluded, pending, seen = [], [], [], set()
    for candidate in candidates:
        key = candidate.listing.listing_id
        if candidate.session_id != session_id or key in seen:
            raise ValueError("跨会话或重复的房源评估")
        seen.add(key)
        if (candidate.constraint_version != constraint_version or candidate.listing.observed_at > now
                or (candidate.expires_at and candidate.expires_at <= now)
                or any(c.observed_at > now for c in candidate.commutes)):
            pending.append(dict(listing_id=key, pending_reasons=["条件版本或证据有效期不符，需重新核验"]))
            continue
        result, limits, facilities = _evaluate(candidate, constraints, required)
        if result["reasons"]:
            excluded.append(result)
        elif result["pending_reasons"]:
            pending.append(result)
        else:
            score = _score(candidate.listing, result, limits, prefs, facilities)
            accepted.append((-score, result["monthly_fen"], result["commute_min"], key, result))
    items = [part[-1] for part in sorted(accepted)]
    for position, item in enumerate(items, 1):
        item["rank"] = position
    return dict(score_version=SCORE_VERSION, constraint_version=constraint_version,
                preference_weights=prefs,
                items=items, excluded=excluded, pending=pending)


class RankingTools:
    """只允许 Coordinator 选取宿主事先授权的评估记录。"""

    def __init__(self, task: Message, candidates: Iterable[RankingCandidate], *,
                 clock: Callable[[], datetime], required_features: Iterable[str] = (),
                 preference_weights: Optional[Mapping[str, int]] = None):
        if task.type != "TASK" or task.recipient != "Coordinator":
            raise ValueError("需要 Coordinator TASK")
        self.task = task.model_copy(deep=True)
        self.constraints = Constraints.model_validate(task.payload["constraints"])
        self.clock = clock
        self.required = tuple(required_features)
        self.weights = None if preference_weights is None else dict(preference_weights)
        self.evidence = {}
        self.rows = {}
        for item in candidates:
            key = item.listing.listing_id
            if item.session_id != task.session_id or key in self.rows:
                raise ValueError("跨会话或重复的评估")
            self.rows[key] = item.model_copy(deep=True)

    @property
    def handlers(self) -> Handlers:
        return {"rank_candidates": self.rank_candidates}

    def rank_candidates(self, call: ToolCall) -> ToolResponse:
        call.check_task(self.task)
        if call.name != "rank_candidates":
            raise ValueError("工具名称不匹配")
        ids = call.args["listing_ids"]
        if not set(ids) <= self.rows.keys():
            return ToolResponse(call_id=call.call_id, status="ERROR", data=None, evidence_refs=[],
                                error=dict(code="OUT_OF_SCOPE", retryable=False, message="未授权的房源"))
        now = self.clock()
        data = rank_candidates((self.rows[key] for key in ids), self.constraints,
                               session_id=self.task.session_id, constraint_version=self.task.constraint_version,
                               now=now, required_features=self.required, preference_weights=self.weights)
        ref = "E-RANK-" + uuid4().hex
        self.evidence[ref] = dict(call=call.model_dump(mode="json"), at=now.isoformat(), result=data)
        status = "PARTIAL" if data["pending"] else "OK" if data["items"] else "EMPTY"
        return ToolResponse(call_id=call.call_id, status=status, data=data, evidence_refs=[ref],
                            error=dict(code="MISSING_DATA", retryable=False, message="部分房源待核实")
                            if data["pending"] else None)
