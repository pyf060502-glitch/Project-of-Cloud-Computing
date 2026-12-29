"""Auditor 选择取证和补问策略，规则结论、收费及草稿均以本次工具登记为准。"""

from datetime import datetime
from typing import Callable

from rental.agents import Tools
from rental.agents.model import ModelClient
from rental.agents.runtime import BusinessAgent, _Blocked, _log, _utcnow
from rental.schemas import Record, Result, Role, Task, check_payload
from rental.tools.cost import Fee


_INSTRUCTIONS = """
只核验本次 listing_ids 的租约和授权材料，不判断是否合法，不保证房源可租。
首批优先用 context.leases 中的 lease_id、version 逐房 read_clauses 读全本；没有编号先 get_listing。
按需同时查挂牌、lookup_reviews 和 context.threads 指向的 read_replies。历史评论不能代替书面证据。
下一批按房源汇总全部原文 evidence_refs 调 check_rules，使用 context.rule_version。
检查转租授权、强制贷款、看房前收费，逐项核实必付性、基数、周期和签约时点。
有争议可 compare_terms。只在会影响判断时用 draft_inquiry 合并一至三个具体问题，
只生成待批草稿，不含个人信息、交易承诺，不发信。口头减免不可抵扣，核对附件与适用租期。
reviews 逐房返回 check_rules 的 review，可附本房 draft_ref。BLOCK 是发现阻断，任务可以完成；
缺规则结果、合同或附件用 UNKNOWN 和 PARTIAL，不能按免费放行。CLEAR 仅代表本次规则未阻断。
有明确收费变化和对应 claim_refs 时可提议 REVISE 给 Analyst，引用真实 target_claim_id。
没有旧判断不编造编号，不自行改账。需补问时向 Coordinator 提议 INQUIRE。两批用尽仍缺材料则交回缺口。
"""

_RULES = {"R01": "隔断限制", "R02": "转租缺书面授权", "R03": "强制租金贷",
          "R04": "额外收费", "R05": "口头优惠", "R06": "看房前强制不可退收费"}
_BLOCKING = {"R01", "R02", "R03", "R06"}
_SOURCES = {"read_clauses", "read_replies", "get_listing", "lookup_reviews"}


def _validate_rules(call, response):
    data = response.data
    report = data["review"]
    check_payload({"reviews": [report]}, "AuditorOutput")
    refs = set(report["evidence_refs"])
    if (report["listing_id"] != call.args["listing_id"] or report["draft_ref"] is not None
            or not data["audit_ref"]
            or data["rule_version"] != call.args["rule_version"]
            or not set(call.args["evidence_refs"]) <= refs or refs != set(response.evidence_refs)):
        raise _Blocked("audit_scope")
    rules = set(report["rule_ids"])
    if not rules <= _RULES.keys() or rules != {hit["rule_id"] for hit in data["hits"]}:
        raise _Blocked("invalid_rule_hits")
    for hit in data["hits"]:
        if (not hit["evidence_refs"] or not set(hit["evidence_refs"]) <= refs
                or hit["blocking"] != (hit["rule_id"] in _BLOCKING)):
            raise _Blocked("invalid_rule_evidence")
    expected = "BLOCK" if rules & _BLOCKING else "UNKNOWN" if report["missing_fields"] else "CLEAR"
    if report["verdict"] != expected:
        raise _Blocked("invalid_verdict")
    seen = set()
    for item in report["fees"]:
        fee = Fee.model_validate(item)
        if "R04" not in rules or fee.fee_id in seen or not set(fee.evidence_refs) <= refs:
            raise _Blocked("invalid_fee_evidence")
        seen.add(fee.fee_id)


def _review(key, records, selected_draft, now):
    rules = None
    drafts = []
    refs = []
    clause_numbers = {}
    for record in records:
        name, data = record["name"], record["data"]
        refs.extend(record["evidence_refs"])
        if name == "check_rules":
            rules = data
        elif name == "draft_inquiry":
            drafts.append(data["draft_ref"])
        elif name == "read_clauses":
            for clause in data["clauses"]:
                clause_numbers[clause["evidence_ref"]] = clause["clause_id"]
    if rules:
        row = dict(rules["review"])
        expiry = rules.get("expires_at")
        if expiry and now >= datetime.fromisoformat(expiry.replace("Z", "+00:00")):
            # 过期附件可能已从净应付项目中扣款，不能继续使用原金额。
            row.update(verdict="BLOCK" if row["verdict"] == "BLOCK" else "UNKNOWN",
                       missing_fields=sorted(set(row["missing_fields"]) | {"attachment_expired"}), fees=[])
    else:
        missing = ["check_rules"]
        if not clause_numbers:
            missing.append("clauses")
        row = dict(listing_id=key, verdict="UNKNOWN", rule_ids=[], fees=[], missing_fields=missing,
                   draft_ref=None, evidence_refs=list(dict.fromkeys(refs)))

    if drafts and row["verdict"] != "BLOCK":
        row["draft_ref"] = selected_draft or drafts[-1]
    notes = [{"BLOCK": "命中阻断规则", "UNKNOWN": "待核实", "CLEAR": "本次规则未阻断"}[row["verdict"]]]
    for hit in rules["hits"] if rules else []:
        rule_id = hit["rule_id"]
        numbers = [clause_numbers[r] for r in hit["evidence_refs"] if r in clause_numbers]
        source = "（第" + "、".join(numbers) + "条）" if numbers else ""
        notes.append(rule_id + " " + _RULES[rule_id] + source)
    if row["fees"]:
        notes.append(f"已识别 {len(row['fees'])} 项必付费用")
    if row["missing_fields"]:
        notes.append("缺口 " + "、".join(row["missing_fields"]))
    if row["draft_ref"]:
        notes.append("补问草稿待审批，未发送")
    return row, key + " " + "，".join(notes)


def _suggestion(task, request, rows):
    if not request:
        return None
    key, target = request["listing_id"], request["target_claim_id"]
    row = next((r for r in rows if r["listing_id"] == key), None)
    if target and target not in task.input["claim_refs"]:
        raise _Blocked("unknown_claim")
    if request["action"] == "REVISE":
        if not target or not row or request["role"] != "Analyst":
            raise _Blocked("invalid_revision")
        if row["verdict"] != "CLEAR" or row["missing_fields"]:
            return None
        return dict(request, reason="依据本次租约审核复核该房的必付费用，仅重算相关账单。")
    if request["action"] == "INQUIRE":
        if not row or not row["draft_ref"] or request["role"] != "Coordinator":
            return None
        return dict(request, reason="请审阅本房补问草稿，发送前须另获授权。")
    if row and row["verdict"] == "BLOCK":
        return None
    return request


class AuditorAgent(BusinessAgent):
    instructions = _INSTRUCTIONS
    prompt_version = "auditor-1.0"

    def __init__(self, client: ModelClient, *, clock: Callable[[], datetime] = _utcnow,
                 record: Callable[[Record], None] = _log):
        super().__init__(Role.AUDITOR, client, clock=clock, record=record)

    def run(self, task: Task, context: Record, tools: Tools) -> Result:
        # 派发记录由宿主提供，仅用于未查询项，不作为可传给模型的来源。
        visible = dict(context)
        scope = visible.pop("scope_refs", {})
        claims = visible.get("claim_listings", {})
        result = super().run(task, visible, tools)
        if not result.output:
            return result
        ids = task.input["listing_ids"]
        request = result.request
        if request and request["target_claim_id"]:
            owner = claims.get(request["target_claim_id"], ids[0] if len(ids) == 1 else None)
            if owner is None or owner != request["listing_id"]:
                result = result.model_copy(update={"request": None})
        rows = {row["listing_id"]: row for row in result.output["reviews"]}
        refs = list(result.evidence_refs)
        for key in ids:
            if key not in rows:
                if not scope.get(key):
                    return super()._stop(task, "missing_assignment_evidence", [])
                refs.append(scope[key])
                rows[key] = dict(listing_id=key, verdict="UNKNOWN", rule_ids=[], fees=[],
                                 missing_fields=["not_investigated"], draft_ref=None,
                                 evidence_refs=[scope[key]])
        return result.model_copy(update={"output": {"reviews": [rows[k] for k in ids]},
                                         "evidence_refs": list(dict.fromkeys(refs))})

    def _check_batch(self, task, calls, history):
        # 先审整批，避免把其他房源的证据用于本房草稿或规则。
        sources = {key: set() for key in task.input["listing_ids"]}
        clauses = {key: set() for key in sources}
        for obs in history:
            if obs["name"] in _SOURCES and obs["status"] != "EMPTY":
                sources[obs["args"]["listing_id"]].update(obs["evidence_refs"])
                if obs["name"] == "read_clauses":
                    clauses[obs["args"]["listing_id"]].update(
                        c["evidence_ref"] for c in obs["data"]["clauses"])
        checked = set()
        for call in calls:
            key = call.args["listing_id"]
            if not set(call.args.get("evidence_refs", [])) <= sources[key]:
                raise _Blocked("audit_source_scope")
            if call.name == "check_rules":
                if not clauses[key] <= set(call.args["evidence_refs"]):
                    raise _Blocked("omitted_clauses")
                if key in checked:
                    raise _Blocked("multiple_rule_reports")
                checked.add(key)
            if call.name == "compare_terms" and "lease_months" in call.args:
                if call.args["lease_months"] != (task.constraints.home or {}).get("lease_months"):
                    raise _Blocked("lease_term_scope")

    def _validate_observation(self, task, call, response):
        data = response.data
        try:
            if call.name == "check_rules":
                _validate_rules(call, response)
            elif call.name == "get_listing":
                if data["listing_id"] != call.args["listing_id"] or not data["lease_id"]:
                    raise _Blocked("invalid_listing")
            elif call.name == "draft_inquiry":
                if not isinstance(data["draft_ref"], str) or not data["text"]:
                    raise _Blocked("invalid_draft")
            elif call.name == "compare_terms":
                if not isinstance(data["comparisons"], list):
                    raise _Blocked("invalid_comparison")
            else:
                field = {"read_clauses": "clauses", "read_replies": "messages", "lookup_reviews": "reviews"}
                if call.name == "read_clauses" and data["version"] != call.args.get("version", data["version"]):
                    raise _Blocked("wrong_lease_version")
                for item in data[field[call.name]]:
                    if item["evidence_ref"] not in response.evidence_refs or not isinstance(item["text"], str):
                        raise _Blocked("invalid_source")
                    if call.name == "read_clauses" and not isinstance(item["clause_id"], str):
                        raise _Blocked("invalid_clause")
        except (KeyError, TypeError, ValueError) as exc:
            raise _Blocked("invalid_audit_data") from exc

    def _report(self, task, history, drafts, request, partial):
        if not history:
            raise _Blocked("no_observations")
        rows, notes = [], []
        now = self.clock()
        for key in task.input["listing_ids"]:
            records = [o for o in history if o["args"]["listing_id"] == key]
            if not records:
                partial = True
                notes.append(key + " 尚未取得材料，需续查")
                continue
            try:
                row, summary = _review(key, records, drafts.get(key), now)
                check_payload({"reviews": [row]}, "AuditorOutput")
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise _Blocked("invalid_audit_data") from exc
            rows.append(row)
            notes.append(summary)
            partial |= row["verdict"] == "UNKNOWN"
        refs = list(dict.fromkeys(ref for o in history for ref in o["evidence_refs"]))
        return Result(status="PARTIAL" if partial else "COMPLETE", summary="。".join(notes),
                      evidence_refs=refs, output={"reviews": rows}, request=_suggestion(task, request, rows))

    def _finish(self, task, result, history):
        if not result.output:
            return result
        reviews = result.output["reviews"]
        drafts = {r["listing_id"]: r["draft_ref"] for r in reviews}
        if len(drafts) != len(reviews):
            raise _Blocked("duplicate_review")
        return self._report(task, history, drafts, result.request, result.status == "PARTIAL")

    def _stop(self, task, reason, history):
        if history and reason in {"deadline", "tool_budget", "round_limit"}:
            try:
                result = self._report(task, history, {}, None, True)
                return result.model_copy(update={"summary": result.summary + "。停止原因：" + reason})
            except _Blocked:
                reason = "invalid_audit_data"
        return super()._stop(task, reason, history)
