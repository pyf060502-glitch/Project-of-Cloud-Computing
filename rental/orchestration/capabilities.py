"""宿主导出的控制协议。调用方只能提交工具参数，身份和版本取自收件事件。"""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, ValidationError, create_model

Text = Annotated[str, Field(min_length=1, max_length=240)]
Keys = Annotated[list[Text], Field(max_length=8)]
Batch = Annotated[list[Text], Field(min_length=1, max_length=8)]
Positive = Annotated[int, Field(gt=0)]
Limit = Annotated[int, Field(ge=0)] | Literal["不限"]
CONFIG = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


def _model(name: str, **fields):
    return create_model(name, __config__=CONFIG, **{
        k: (v if isinstance(v, tuple) else (v, ...)) for k, v in fields.items()
    })


RequirementFields = _model(
    "RequirementFields", destination=(Literal["中关村", "望京"], None),
    monthly=(Limit, None), upfront=(Limit, None), commute=(Limit, None), count=(Positive, None),
    days_per_month=(Annotated[int, Field(ge=0, le=31)], None), move_in=(Text, None))

SCHEMAS = {
    "parse_query": dict(message_id=Text),
    "update_requirements": dict(message_id=Text, fields=RequirementFields),
    "list_permissions": {}, "list_capabilities": {}, "list_roles": {}, "list_tasks": {},
    "inspect_state": {}, "rank_candidates": {}, "read_plan": {},
    "get_permission_status": dict(request_id=Text),
    "request_permission": dict(capability=Text, objects=Keys, reason=Text, uses=(Positive, 1)),
    "supplement_request": dict(request_id=Text, reason=Text),
    "search_memory": dict(ids=Batch),
    "get_evidence": dict(listing_id=Text, ref=Text),
    "get_listing": dict(listing_id=Text),
    "submit_plan": dict(steps=Batch, revision=Literal[0]),
    "update_plan": dict(steps=Keys, revision=Positive),
    "delegate_task": dict(role=Literal["Scout", "Analyst"], goal=Text, done_when=Text,
                          ids=Keys, grants=Keys, checks=Batch),
    "cancel_task": dict(task_id=Text),
    "ask_user": dict(question=Text),
    "request_review": dict(ids=Keys, reason=Text),
    "propose": dict(kind=Literal["relax", "visit", "external", "recommendation", "no_match"],
                    ids=Keys, reason=Text),
    "exclude": dict(listing_id=Text, distance_km=Annotated[float, Field(ge=0)], reason=Text),
    "reconsider": dict(decision_id=Text, evidence_refs=Batch),
    "verify_listings": dict(limit=Annotated[int, Field(ge=1, le=8)]),
    "lookup_commute": dict(ids=Batch), "calculate_cost": dict(ids=Batch),
    "audit_lease": dict(ids=Batch),
    "verify_commute": dict(listing_id=Text),
    "inspect_decision": dict(decision_id=Text),
    "check_constraints": dict(decision_id=Text),
    "submit_review": dict(decision_id=Text, version=Positive, verdict=Literal["PASS", "WARNING", "REVIEW", "BLOCK"],
                          reason=Text, evidence_refs=Keys, suggestion=(str, "")),
    "review_permission": dict(request_id=Text, verdict=Literal["APPROVE", "DENY", "MORE"], reason=Text,
                              objects=(Keys | None, None), uses=(Positive | None, None)),
}
MODELS = {k: _model(k, **fields) for k, fields in SCHEMAS.items()}

COMMON = {"list_permissions", "list_capabilities", "list_roles", "request_permission",
          "supplement_request", "get_permission_status"}
BUSINESS = {"Scout": {"verify_listings"}, "Analyst": {"lookup_commute", "calculate_cost"}}
READ = {"get_evidence", "search_memory", "get_listing"}
CONTROL = {"delegate_task", "ask_user", "request_permission", "supplement_request",
           "request_review", "propose", "exclude", "reconsider", "review_permission"}
MANAGER = COMMON | READ | {"parse_query", "update_requirements", "inspect_state", "rank_candidates", "list_tasks", "read_plan",
                           "submit_plan", "update_plan", "cancel_task"} | (CONTROL - {"review_permission"})
SUPERVISOR = COMMON | READ | {"inspect_decision", "check_constraints", "submit_review",
                             "review_permission", "verify_commute", "read_plan", "list_tasks"}
LEASE = COMMON | READ | {"audit_lease"}
ROLES = {"Coordinator": MANAGER, "Auditor": SUPERVISOR | LEASE,
         **{role: COMMON | READ | names for role, names in BUSINESS.items()}}
DELEGABLE = COMMON | READ | set.union(*BUSINESS.values())


def arguments(name: str, raw: dict) -> dict:
    if name not in MODELS:
        raise ValueError("UNKNOWN_CAPABILITY")
    try:
        data = MODELS[name].model_validate(raw).model_dump(exclude_none=True)
    except ValidationError as exc:
        issue = exc.errors(include_input=False)[0]
        raise ValueError(f"INVALID_ARGUMENT {issue['loc']} {issue['type']}") from None
    for key in ("ids", "grants", "checks", "objects", "evidence_refs"):
        if key in data and len(data[key]) != len(set(data[key])):
            raise ValueError("DUPLICATE_ARGUMENT")
    return data
