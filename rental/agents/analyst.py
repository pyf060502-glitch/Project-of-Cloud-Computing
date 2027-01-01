"""Analyst 根据模型选择的调查方案，从当前派发的工具记录重建生活适配结果。"""

from datetime import datetime
from typing import Callable

from rental.adapters.demo import COMMUTE_PERIOD
from rental.tools.transit import breakdown, selected_route
from rental.agents import Tools
from rental.agents.model import ModelClient
from rental.agents.runtime import BusinessAgent, _Blocked, _log, _utcnow
from rental.schemas import Record, Result, Role, Task, check_payload


_INSTRUCTIONS = f"""
只调查 input.listing_ids 中房源的 checks 项。两批内优先核对最可能改变结论的问题。
常规通勤先 lookup_commute，教学汇总表工作日早高峰用 {COMMUTE_PERIOD}。按 record_id 查账，
仅 symmetric=true 可往返共用。calculate_cost 的 travel_days 按每月天数分组，不能混用路线。
仅 COST 时使用 context.fares，不重查通勤。按 context.fee_refs_by_listing 传入该房全部收费编号，
没有费用编号也不能自行断言已完成审查。只引用工具账单，不改金额。暂算可建议 Auditor 复核。
有作息或经停需求时按授权入口、时刻和方式查 route，结合 search_poi 核对类别与营业时间。
去程从住宅到工作入口，返程反向。不同作息须分别授权，缺返程不得反推对称。
沿途命中只作线索，按预计到店时刻和停留核验。软偏好失败时保留直达备选。
错过末班或店铺关闭时尝试允许的替代方案，不把单次失败泛化。route.via 用入口和停留分钟，
check_trip 用完整 direct 和可选 via 分段以及真实 stops，UNDECIDED 用 BOTH，歧义影响选择才追问。
按房源选择有证据的方案，trip_ref 取 check_trip 的 trip_ref 或汇总 record_id，cost_ref 取账单。
逐套交付 assessments，缺证填 null 并标明缺口。尚需第三轮则给出 PARTIAL 与具体续查请求。
不能自行放宽要求、联系其他角色或宣布最终合格。
"""


def _money(fen):
    return "未知" if fen is None else f"{fen // 100}.{fen % 100:02d}元"


def _bill_notes(bill):
    notes = ["已核费" if bill["basis"] == "REVIEWED" else "暂算，待核费"]
    for key, label in (("monthly", "月总"), ("upfront", "签约")):
        text = label + _money(bill[key + "_fen"])
        budget = bill["budget"][key]
        if budget["status"] == "OVER":
            text += "，超出" + _money(-budget["margin_fen"])
        notes.append(text)
    if bill["assumptions"]["utilities_estimated"]:
        notes.append("水电为估算")
    return notes


def _select(options, wanted):
    if wanted is not None:
        if wanted not in options:
            raise _Blocked("mismatched_evidence")
        return options[wanted]
    if len(options) == 1:
        return next(iter(options.values()))
    return None


def _choose_trip(trips, wanted):
    selected = _select(trips, wanted)
    # 两个方向各有唯一核验记录时，不能挑较快方向掩盖另一程超限。
    if len(trips) == 2 and all("routes" in t for t in trips.values()):
        first, second = (t["routes"]["direct"] for t in trips.values())
        if (first["origin"], first["destination"]) == (second["destination"], second["origin"]):
            return min(trips.values(), key=lambda t: (-t["commute_min"], t["routes"]["direct"]["route_ref"]))
    return selected


def _assessment(task, key, observations, choice, now):
    """允许模型选择已核验的方案，金额、时长及状态均取自绑定工具。"""
    refs, notes, gaps = [], [], set()
    trips, bills = {}, {}
    for obs in observations:
        data = obs["data"]
        refs.extend(obs["evidence_refs"])
        if "gap" in data:
            gaps.add(data["gap"])
        elif obs["name"] == "lookup_commute":
            trips[data["record_id"]] = data
        elif obs["name"] == "check_trip":
            trips[data["trip_ref"]] = data
        elif obs["name"] == "calculate_cost":
            bills[data["cost_ref"]] = data
        elif obs["name"] == "search_poi":
            category = obs["args"]["category"]
            pois = data["pois"]
            if not pois:
                notes.append(category + " 本次范围未找到设施")
            elif any(p["stay_state"] == "OPEN" for p in pois):
                notes.append(category + " 预计到店时可停留，实际到店以路线核验为准")
            elif any(p["stay_state"] == "UNKNOWN" for p in pois):
                notes.append(category + " 营业时间未知")
            else:
                notes.append(category + " 已查门店无法在预计时段停留")
        elif obs["name"] == "route":
            for failure in data["failures"]:
                if failure["reason"] == "MISSED_LAST":
                    notes.append(f"一条换乘方案错过末班（到站 {failure['reached_at']}，末班 {failure['last_at']}）")
                else:
                    notes.append("备选路线受限 " + failure["reason"])

    row = dict(listing_id=key, commute_min=None, distance_m=None, via_min=None, trip_ref=None,
               monthly_fen=None, upfront_fen=None, cost_ref=None, basis="PROVISIONAL")
    bill = _select(bills, choice.get("cost_ref"))
    if bill:
        expiry = bill.get("review_expires_at")
        if expiry and datetime.fromisoformat(expiry.replace("Z", "+00:00")) <= now:
            raise _Blocked("expired_review")
        row.update({k: bill[k] for k in ("monthly_fen", "upfront_fen", "basis", "cost_ref")})
        refs.extend(bill.get("review_refs", []))
        refs.extend(bill.get("fare_refs", []))
        gaps.update(bill["missing_fields"])
        notes.extend(_bill_notes(bill))
        reused = bill.get("reused_commute")
        if reused:
            trips[reused["record_id"]] = reused
    elif "COST" in task.input["checks"]:
        gaps.add("calculate_cost")

    trip = _choose_trip(trips, choice.get("trip_ref"))
    if trip:
        ref = trip.get("trip_ref") or trip["record_id"]
        row.update(trip_ref=ref, commute_min=trip["commute_min"],
                   distance_m=trip.get("distance_m"), via_min=trip.get("via_min"))
        gaps.update(trip.get("missing_fields", []))
        if trip["commute_min"] is None:
            gaps.add("commute_min")
        else:
            notes.append(f"直接通勤 {trip['commute_min']} 分钟")
        if "routes" in trip:
            routes = trip["routes"]
            refs.extend(r["route_ref"] for r in routes.values())
            if row["via_min"] is not None:
                notes.append(f"含经停 {row['via_min']} 分钟")
            if trip["needs_clarification"]:
                gaps.add("routine.limit_scope")
                notes.append("需确认时限是否包含经停")
            if trip["state"] == "UNKNOWN" and not trip["missing_fields"]:
                gaps.add("trip.state")
            if trip["conflicts"]:
                notes.append("当前方案冲突 " + "、".join(trip["conflicts"]))
            for need in trip["amenities"]:
                notes.append(need["category"] + " " + need["state"])
            chosen = selected_route(trip)
            parts = breakdown(chosen)
            notes.append(f"步行{parts['walk']}、候车{parts['wait']}、乘车{parts['ride']}、"
                         f"停留{parts['stay']}分钟，换乘{parts['transfers']}次，到达{chosen['arrive_at']}")
            selected = chosen["route_ref"]
            for other in trips.values():
                if other is trip or "routes" not in other:
                    continue
                reverse = other["routes"]["direct"]
                if (reverse["origin"], reverse["destination"]) == (chosen["destination"], chosen["origin"]):
                    notes.append(f"反向直达 {other['commute_min']} 分钟，{other['state']}")
                    gaps.update(other["missing_fields"])
                    if other["state"] != "USABLE":
                        gaps.add("reverse_trip." + other["state"])
        else:
            selected = ref
            limit = (task.constraints.work or {}).get("commute_limit_min")
            if limit is not None and row["commute_min"] is not None and row["commute_min"] > limit:
                notes.append(f"超过通勤上限 {row['commute_min'] - limit} 分钟")
        if bill and bill.get("fare_refs") and selected not in bill["fare_refs"]:
            raise _Blocked("inconsistent_fare")
    elif "TRIP" in task.input["checks"]:
        gaps.add("check_trip" if task.constraints.routine or task.constraints.amenities else "commute_min")

    row.update(missing_fields=sorted(gaps), evidence_refs=list(dict.fromkeys(refs)))
    check_payload(row, "Assessment")
    if gaps - {"fee_review"}:
        notes.append("待核实 " + "、".join(sorted(gaps - {"fee_review"})))
    return row, key + " " + "，".join(notes)


class AnalystAgent(BusinessAgent):
    instructions = _INSTRUCTIONS
    prompt_version = "analyst-1.1"

    def __init__(self, client: ModelClient, *, clock: Callable[[], datetime] = _utcnow,
                 record: Callable[[Record], None] = _log):
        super().__init__(Role.ANALYST, client, clock=clock, record=record)

    def run(self, task: Task, context: Record, tools: Tools) -> Result:
        allowed = {"get_listing"}
        if "COST" in task.input["checks"]:
            allowed.add("calculate_cost")
        if "TRIP" in task.input["checks"]:
            allowed.update({"resolve_place", "route", "search_poi", "check_trip"})
            if not task.constraints.routine and not task.constraints.amenities:
                allowed.add("lookup_commute")
        return super().run(task, context, {k: v for k, v in tools.items() if k in allowed})

    def _check_batch(self, task, calls, history):
        known = set(task.evidence_refs)
        for obs in history:
            known.update(obs["evidence_refs"])
        for call in calls:
            if call.name == "calculate_cost":
                for group in call.args["travel_days"]:
                    if not {group["outbound_ref"], group["inbound_ref"]} <= known:
                        raise _Blocked("unregistered_fare")
            elif call.name == "search_poi":
                ref = call.args["area_or_path"].get("route_ref")
                if ref and ref not in known:
                    raise _Blocked("unregistered_route")

    def _validate_observation(self, task, call, response):
        data = response.data
        key = data.get("listing_id")
        if (key is not None and key not in task.input["listing_ids"]) or (
                "listing_id" in call.args and key != call.args["listing_id"]):
            raise _Blocked("listing_scope")
        if "gap" in data and response.status == "PARTIAL":
            return
        ref_field = {"calculate_cost": "cost_ref", "check_trip": "trip_ref",
                     "lookup_commute": "record_id"}.get(call.name)
        if ref_field and (not key or data.get(ref_field) not in response.evidence_refs):
            raise _Blocked("unregistered_result")
        if call.name == "calculate_cost":
            review = data.get("review_refs", [])
            if (not isinstance(review, list) or not all(isinstance(r, str) for r in review)
                    or not set(review) <= set(task.evidence_refs)):
                raise _Blocked("unregistered_review")
            expected = {g[k] for g in call.args["travel_days"] for k in ("outbound_ref", "inbound_ref")}
            fares = data.get("fare_refs", list(expected))
            if (not isinstance(fares, list) or not all(isinstance(r, str) for r in fares)
                    or set(fares) != expected):
                raise _Blocked("inconsistent_fare")
            if "reused_commute" in data and (not isinstance(data["reused_commute"], dict)
                    or data["reused_commute"].get("record_id") not in fares):
                raise _Blocked("inconsistent_fare")
        if call.name == "route" and (not isinstance(data.get("routes"), list)
                or not isinstance(data.get("failures"), list)
                or any(not isinstance(r, dict) or r.get("route_ref") not in response.evidence_refs
                       for r in data["routes"])):
            raise _Blocked("invalid_route")
        if call.name == "search_poi" and not isinstance(data.get("pois"), list):
            raise _Blocked("invalid_poi")
        if call.name == "lookup_commute" and data.get("period") != call.args["period"]:
            raise _Blocked("wrong_period")

    def _report(self, task, history, choices, request, partial):
        if not history:
            raise _Blocked("no_observations")
        rows, summaries = [], []
        refs = [ref for obs in history for ref in obs["evidence_refs"]]
        for key in task.input["listing_ids"]:
            records = [obs for obs in history if obs["data"].get("listing_id") == key]
            if not records:
                partial = True
                summaries.append(key + " 尚无可用的房源证据")
                continue
            try:
                row, note = _assessment(task, key, records, choices.get(key, {}), self.clock())
            except (TypeError, KeyError, ValueError, AttributeError) as exc:
                raise _Blocked("invalid_analyst_data") from exc
            rows.append(row)
            summaries.append(note)
            refs.extend(row["evidence_refs"])
            partial |= bool(set(row["missing_fields"]) - {"fee_review"})
        return Result(status="PARTIAL" if partial else "COMPLETE", summary="。".join(summaries),
                      output={"assessments": rows}, evidence_refs=list(dict.fromkeys(refs)), request=request)

    def _finish(self, task, result, history):
        if result.output is None:
            return result
        items = result.output["assessments"]
        choices = {item["listing_id"]: item for item in items}
        if len(items) != len(choices):
            raise _Blocked("duplicate_assessment")
        return self._report(task, history, choices, result.request, result.status == "PARTIAL")

    def _stop(self, task, reason, history):
        if history and reason in {"round_limit", "tool_budget", "deadline"}:
            try:
                result = self._report(task, history, {}, None, True)
                return result.model_copy(update={"summary": result.summary + "。停止原因：" + reason})
            except _Blocked:
                reason = "invalid_analyst_data"
        return super()._stop(task, reason, history)
