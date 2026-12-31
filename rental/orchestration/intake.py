"""核对管家提出的条件与用户原话，合并补充信息并检查业务前置条件。"""

import re
from copy import deepcopy
from datetime import date

from rental import requirements
from rental.schemas import Constraints

# 管家工具的时间和金额分别用分钟、元，写入业务契约才换算为分。
_PATHS = {
    "destination": ("work", "destination"), "days_per_month": ("work", "days_per_month"),
    "move_in": ("home", "move_in"), "commute": ("work", "commute_limit_min"),
    "monthly": ("budget", "monthly_fen"), "upfront": ("budget", "upfront_fen"),
}
LABELS = dict(destination="工作地（中关村或望京）", monthly="包含水电和通勤的月总预算",
              move_in="入住日期（如 2027-02-01）", days_per_month="每月通勤天数",
              commute="单程通勤上限", upfront="签约支出上限")
_EXTRA = {
    "move_in": re.compile(r"(?:(?:计划)?入住(?:日期?)?(?:为|是|:)?|(?=\d{4}-\d\d-\d\d入住))"
                          r"(\d{4}-\d\d-\d\d)(?:入住)?"),
    "days_per_month": re.compile(r"(?:每月|一个月|月均)(?:上班|工作|通勤)(\d{1,2})天"),
}
_UNLIMITED = {"monthly": "月总(?:预算|支出)?", "upfront": "签约(?:预算|支出)?", "commute": "(?:单程)?通勤(?:时间)?"}
_REQUIRED = {
    "verify_listings": ("move_in",), "lookup_commute": ("destination",),
    "verify_commute": ("destination",), "exclude": ("destination", "commute"),
    "calculate_cost": ("destination", "monthly", "days_per_month"),
    "rank_candidates": tuple(_PATHS), "recommendation": tuple(_PATHS), "no_match": tuple(_PATHS),
}


def _value(field: str, raw: str):
    if field == "destination":
        return raw
    if field == "move_in":
        return date.fromisoformat(raw).isoformat()
    return requirements.quantity(raw)


def _values(field: str, text: str) -> set:
    """只校验本次提交的字段，不要求模型先运行整句解析工具。"""
    rule = _EXTRA.get(field) or requirements.field_rule(field)
    values = set()
    for match in rule.finditer(text):
        if re.search(r"(?:不要|不是|不在|排除|不去|不想去|不接受)$", text[:match.start()]):
            raise ValueError("NEGATED_FIELD " + field)
        if field in {"monthly", "upfront"} and re.match(r"(?:\.\d|\d|万)", text[match.end():]):
            raise ValueError("INVALID_AMOUNT " + field)
        values.add(_value(field, match[1]))
    if field in _UNLIMITED and re.search(_UNLIMITED[field] + "不限", text):
        values.add("不限")
    return values


def propose_fields(text: str) -> dict:
    """仅由 parse_query 工具调用。补充日期和天数，保留旧解析器对未知条件的拒绝。"""
    text = requirements.normalized_text(text)
    fields = {}
    for field, rule in _EXTRA.items():
        values = _values(field, text)
        if len(values) > 1:
            raise ValueError("CONFLICTING_FIELD " + field)
        if values:
            fields[field] = values.pop()
            text = rule.sub(",", text)
    for field, prefix in _UNLIMITED.items():
        text, count = re.subn(prefix + "不限", ",", text)
        if count:
            fields[field] = "不限"
    parsed = requirements.parse_query(text)
    if fields.keys() & parsed.keys():
        raise ValueError("CONFLICTING_LIMIT")
    return {**parsed, **fields}


def user_text(data: dict, message_id: str) -> str:
    for message in data["messages"]:
        if message["role"] == "user" and message["id"] == message_id:
            return message["content"]
    raise ValueError("USER_MESSAGE_REQUIRED")


def merge_requirements(data: dict, message_id: str, fields: dict) -> dict:
    """按字段保留来源。只能补齐或重复确认，冲突不能覆盖已确认条件。"""
    if not fields:
        raise ValueError("EMPTY_REQUIREMENTS")
    text = requirements.normalized_text(user_text(data, message_id))
    draft = deepcopy(data["constraints"])
    target = data["target"]
    for field, value in fields.items():
        if _values(field, text) != {value}:
            raise ValueError("UNSUPPORTED_OR_AMBIGUOUS " + field)
        if field == "count":
            if not data["focus"]:
                if target is not None and target != value:
                    raise ValueError("CONFLICTING_FIELD count")
                target = value
            continue
        section, key = _PATHS[field]
        actual = None if value == "不限" else value
        if field in {"monthly", "upfront"} and actual is not None:
            actual *= 100
        dest = draft.setdefault(section, {})
        if key in dest and dest[key] != actual:
            raise ValueError("CONFLICTING_FIELD " + field)
        dest[key] = actual
    checked = Constraints.model_validate(draft).model_dump(mode="json", exclude_unset=True)
    if data.get("final") or any(task["status"] == "ACTIVE" for task in data["tasks"].values()):
        raise ValueError("REQUIREMENTS_IN_USE")
    if checked != data["constraints"] or target != data["target"]:
        data["requirements_revision"] += 1
        data.update(constraints=checked, target=target)
    for field in fields:
        data["sources"].setdefault(field, message_id)
    return dict(revision=data["requirements_revision"], accepted=list(fields))


def missing(constraints: dict, action: str) -> list[str]:
    return [field for field in _REQUIRED.get(action, ())
            if _PATHS[field][1] not in constraints.get(_PATHS[field][0], {})]


def require_inputs(constraints: dict, action: str) -> None:
    gaps = missing(constraints, action)
    if gaps:
        raise ValueError("MISSING_REQUIREMENTS " + ",".join(gaps))
    if action == "exclude" and constraints["work"]["commute_limit_min"] is None:
        raise ValueError("NO_COMMUTE_LIMIT")
