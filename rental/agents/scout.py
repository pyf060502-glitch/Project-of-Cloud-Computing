"""模型决定查什么、如何补搜以及候选优先级，程序按当次工具证据核准交付。"""

from collections import defaultdict
from datetime import date, datetime
from itertools import product
from typing import Callable

from rental.agents.model import ModelClient
from rental.agents.runtime import BusinessAgent, _Blocked, _log, _utcnow
from rental.schemas import Record, Result, Role, Task, check_payload


_INSTRUCTIONS = """
你只负责寻房。根据目标、已查范围和新证据选择策略，在 summary 说明原因和停止条件。
从授权区域和渠道检索，优先查小样本全量。单页大小与 input.limit 分开，后者只限制去重后交付数。
有 access_hint 和对应证据时可先 find_stops，按返回的区域、站点和合理半径补搜。
没有可靠线路时建议管家补查，不猜班次或宣称可达。翻页沿用原参数和游标。
对检索命中或宿主已授权的 listing_ids，同批查各套 get_listing、全组 deduplicate、
按用户 move_in 查 check_availability。缺入住日时请管家澄清。预算不够时优先核实可行的一组。
只交付有地点、规格符合、在租有效的独立候选，按优先级排列。保留同房来源和缺失项，
报价冲突、疑似重复、硬条件未知或过期须待核实。月租合格不能证明总费用合格。
仅引用实际 scope_id 和证据。仍需续派时返回 PARTIAL 和已查范围，可建议 INVESTIGATE。
不做最终推荐、不预约。不要把查不到或局部空页说成全局无房。
"""


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _pairs(args):
    return set(product(args["area_ids"], args["source_ids"]))


class _Evidence:
    """仅从宿主实际执行过的查询建立索引，模型不能填写核验事实。"""

    def __init__(self, task, history):
        self.task = task
        self.refs = defaultdict(list)
        self.details, self.live, self.hits = {}, {}, {}
        self.groups = {}
        self.scopes, self.pages = {}, {}
        self.incomplete = False
        self.all_refs = []
        for obs in history:
            name, args, data = obs["name"], obs["args"], obs["data"]
            self.all_refs.extend(obs["evidence_refs"])
            if obs["status"] == "PARTIAL":
                self.incomplete = True
            if name == "search_listings":
                self._page(args, data, obs)
            elif name == "get_listing":
                key = args["listing_id"]
                if data["listing_id"] != key or data["source_id"] not in task.input["source_ids"]:
                    raise _Blocked("detail_scope")
                self._remember(key, obs)
                self.details[key] = data
            elif name == "check_availability":
                for item in data["items"]:
                    key = item["listing_id"]
                    if key not in args["listing_ids"]:
                        raise _Blocked("availability_scope")
                    self._remember(key, obs)
                    self.live[key] = item
            elif name == "deduplicate":
                self._groups(args, data, obs)

    def _remember(self, key, obs):
        if key in self.task.input["exclude_ids"]:
            raise _Blocked("excluded_listing")
        self.refs[key].extend(obs["evidence_refs"])

    def _page(self, args, data, obs):
        scope = data["scope_id"]
        if not isinstance(scope, str) or not scope:
            raise _Blocked("invalid_scope")
        self.scopes[scope] = args
        self.pages[scope] = data["next_cursor"]
        for item in data["items"]:
            key = item["listing_id"]
            if item["source_id"] not in args["source_ids"]:
                raise _Blocked("source_scope")
            self._remember(key, obs)
            self.hits[key] = item

    def _groups(self, args, data, obs):
        # 只有一次覆盖全部待比较房源的映射才能证明实体彼此独立。
        groups = {}
        for group in data["groups"]:
            members = group["member_ids"]
            if group["canonical_id"] not in members or group["match"] not in (
                    "DISTINCT", "EXACT", "POSSIBLE"):
                raise _Blocked("invalid_group")
            if group["match"] == "DISTINCT" and len(members) != 1:
                raise _Blocked("invalid_group")
            for key in members:
                if key in groups or key not in args["listing_ids"]:
                    raise _Blocked("invalid_group")
                groups[key] = group
                self._remember(key, obs)
        self.groups = groups

    def exhausted(self):
        covered = set()
        home = self.task.constraints.home or {}
        budget = self.task.constraints.budget
        hard = dict(home, rent_max_fen=budget.monthly_fen if budget else None)
        for scope, args in self.scopes.items():
            if self.pages[scope] or args.get("stop_ids") or args.get("query"):
                continue
            if any(hard.get(k) != v for k, v in args["filters"].items()):
                continue
            covered.update(_pairs(args))
        return not self.incomplete and _pairs(self.task.input) <= covered

    def _problem(self, key, now):
        """返回排除理由和是否待补证，状态不从自然语言反推。"""
        row = self.details.get(key)
        if not row:
            return "待核实房源详情", True
        hit = self.hits.get(key)
        if hit and any(hit[k] != row[k] for k in ("source_id", "source_version", "place_id", "rent_fen")):
            return "待核实挂牌版本或报价变化", True
        if not row["place_id"]:
            gaps = sorted(set(row["missing_fields"]) - {"place_id"})
            return "待核实地点 place_id" + ("，另缺 " + "、".join(gaps) if gaps else ""), True
        if _instant(row["observed_at"]) > now:
            return "待核实挂牌生效时间", True
        home = self.task.constraints.home or {}
        for field in ("rental_type", "bedrooms", "private_bath", "lease_months"):
            if field not in home:
                continue
            value = (row if field == "lease_months" else row["spec"]).get(field)
            if value is None or field in row["missing_fields"]:
                return "待核实硬条件 " + field, True
            if type(value) is not type(home[field]) or value != home[field]:
                return "不符合硬条件 " + field, False
        budget = self.task.constraints.budget
        if budget and budget.monthly_fen is not None:
            if row["rent_fen"] is None:
                return "待核实月租", True
            if row["rent_fen"] > budget.monthly_fen:
                return "仅月租已超过月总上限", False
        state = self.live.get(key)
        if not home.get("move_in") or not state:
            return "待核实入住日和在租状态", True
        if not _instant(state["observed_at"]) <= now < _instant(state["expires_at"]):
            return "待核实在租记录，证据不在有效期内", True
        if state["state"] == "UNAVAILABLE":
            return "计划入住日不可租", False
        if state["state"] != "AVAILABLE" or not state["available_from"]:
            return "待核实在租状态", True
        if date.fromisoformat(state["available_from"]) > date.fromisoformat(home["move_in"]):
            return "可入住日过晚", False
        return None, False

    def output(self, order, now):
        candidates, excluded = [], []
        pending = self.incomplete
        limit = self.task.input["limit"]
        for key in dict.fromkeys(order + list(self.refs)):
            if key not in self.refs:
                raise _Blocked("unsupported_candidate")
            group = self.groups.get(key)
            members = group["member_ids"] if group else [key]
            evidence = list(dict.fromkeys(ref for k in members for ref in self.refs[k]))
            reason, unresolved = None, False
            if len(self.refs) > 1 and self.groups.keys() != self.refs.keys():
                reason, unresolved = "待核实跨渠道去重映射", True
            elif group and group["match"] == "POSSIBLE":
                reason, unresolved = "待核实疑似重复挂牌", True
            elif group and group["canonical_id"] != key:
                reason = "同一房屋单元，归入 " + group["canonical_id"]
            else:
                for member in members:
                    reason, unresolved = self._problem(member, now)
                    if reason:
                        break
                if not reason and len({(self.details[k]["rent_fen"], self.details[k]["place_id"])
                                       for k in members}) > 1:
                    reason, unresolved = "待核实同房报价或地点冲突", True
                if not reason and len(candidates) >= limit:
                    reason = "已达到本轮候选上限"
                if not reason and key not in order:
                    reason, unresolved = "未获本轮提名，待复核", True
            if reason:
                pending |= unresolved
                excluded.append(dict(listing_id=key, reason=reason, evidence_refs=evidence))
                continue
            row = self.details[key]
            missing = set(row["missing_fields"]) | {k for k, v in row["spec"].items() if v is None}
            candidates.append(dict(listing_id=key, place_id=row["place_id"],
                                   source_ids=sorted({self.details[k]["source_id"] for k in members}),
                                   missing_fields=sorted(missing), evidence_refs=evidence))
        return dict(candidates=candidates, excluded=excluded, searched_scopes=list(self.scopes),
                    exhausted=self.exhausted()), pending


class ScoutAgent(BusinessAgent):
    """每次调用使用独立证据集。续派由宿主提供授权编号并重新核验。"""

    instructions = _INSTRUCTIONS
    prompt_version = "scout-1.0"

    def __init__(self, client: ModelClient, *, clock: Callable[[], datetime] = _utcnow,
                 record: Callable[[Record], None] = _log):
        super().__init__(Role.SCOUT, client, clock=clock, record=record)

    def _validate_observation(self, task, call, response):
        data, args = response.data, call.args
        try:
            if call.name == "find_stops":
                for stop in data["stops"]:
                    if stop["area_id"] not in args["area_ids"] or not isinstance(stop["stop_id"], str):
                        raise _Blocked("invalid_stop")
            elif call.name == "resolve_place":
                if not isinstance(data["places"], list):
                    raise _Blocked("invalid_places")
            elif call.name == "search_listings":
                if not isinstance(data["items"], list) or len(data["items"]) > args["limit"]:
                    raise _Blocked("invalid_search_result")
                for item in data["items"]:
                    if (item["source_id"] not in args["source_ids"]
                            or item["listing_id"] in task.input["exclude_ids"]):
                        raise _Blocked("invalid_search_result")
            elif call.name == "get_listing":
                if (data["listing_id"] != args["listing_id"] or data["source_id"] not in task.input["source_ids"]
                        or not isinstance(data["spec"], dict) or not isinstance(data["missing_fields"], list)
                        or not data["source_version"]):
                    raise _Blocked("invalid_detail")
            elif call.name == "check_availability":
                if any(row["listing_id"] not in args["listing_ids"] for row in data["items"]):
                    raise _Blocked("invalid_availability")
            elif call.name == "deduplicate":
                if any(not set(g["member_ids"]) <= set(args["listing_ids"]) for g in data["groups"]):
                    raise _Blocked("invalid_group")
        except (KeyError, TypeError) as exc:
            raise _Blocked("invalid_scout_data") from exc

    def _check_batch(self, task, calls, history):
        hint = task.input.get("access_hint")
        stops = {(s["area_id"], s["stop_id"]) for obs in history if obs["name"] == "find_stops"
                 for s in obs["data"]["stops"]}
        for call in calls:
            args = call.args
            if call.name == "find_stops":
                if not hint or not task.evidence_refs or any(args[k] != v for k, v in hint.items()):
                    raise _Blocked("unsupported_line")
            if call.name == "search_listings":
                for stop in args.get("stop_ids", []):
                    if not any((area, stop) in stops for area in args["area_ids"]):
                        raise _Blocked("unsupported_stop")
            if call.name == "check_availability":
                if args["move_in"] != (task.constraints.home or {}).get("move_in"):
                    raise _Blocked("move_in_scope")

    def _verified(self, task, history, order):
        if not history:
            raise _Blocked("no_observations")
        try:
            facts = _Evidence(task, history)
            output, pending = facts.output(order, self.clock())
            check_payload(output, "ScoutOutput")
            return output, pending, list(dict.fromkeys(facts.all_refs))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise _Blocked("invalid_scout_data") from exc

    def _finish(self, task: Task, result: Result, history: list) -> Result:
        if result.output is None:
            return result
        order = [item["listing_id"] for item in result.output["candidates"]]
        output, pending, observed = self._verified(task, history, order)
        count = len(output["candidates"])
        enough = count == task.input["limit"]
        done = enough or (output["exhausted"] and not pending)
        status = "COMPLETE" if done and result.status == "COMPLETE" else "PARTIAL"
        refs = list(dict.fromkeys(observed + result.evidence_refs))
        summary = result.summary
        if (order != [c["listing_id"] for c in output["candidates"]] or status != result.status
                or result.output["exhausted"] != output["exhausted"]
                or result.output["searched_scopes"] != output["searched_scopes"]):
            summary = f"按证据复核后保留 {count} 套，暂不交付 {len(output['excluded'])} 条挂牌。"
            if not output["exhausted"]:
                summary += "授权范围尚未查尽。"
        return Result(status=status, summary=summary, output=output,
                      evidence_refs=refs, request=result.request)

    def _stop(self, task, reason, history):
        if history and reason in {"round_limit", "tool_budget", "tool_error", "deadline"}:
            details = [o["args"]["listing_id"] for o in history if o["name"] == "get_listing"]
            try:
                output, _, refs = self._verified(task, history, details)
                return Result(status="PARTIAL", summary="保留已查证据，停止原因：" + reason,
                              output=output, request=None, evidence_refs=refs)
            except _Blocked:
                reason = "invalid_scout_data"
        return super()._stop(task, reason, history)
