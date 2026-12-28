"""A/B 共用的 v1.0 边界模型。角色专用字段和工具权限复用仓库 Schema。"""

import json
from datetime import date, datetime
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import ClassVar, Literal, Optional

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import AwareDatetime, BaseModel, ConfigDict, JsonValue, NonNegativeInt, model_validator

PROTOCOL_DIR = (Path(__file__).resolve().parents[1] / "docs" /
                "12-智能体接口与协作协议" / "05-通信协议")
Record = dict[str, JsonValue]


class SnapshotRow(BaseModel):
    """同一次导入的只读记录。原始列与业务详情分开，避免整行传入提示词。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    source_id: str
    source_version: str
    observed_at: AwareDatetime
    listing_id: str


class HousingSpec(BaseModel):
    model_config = SnapshotRow.model_config
    rental_type: str
    bedrooms: int
    private_bath: bool
    kitchen: Optional[bool]
    lift: Optional[bool]
    sunlight: Optional[str]
    soundproofing: Optional[str]


class Listing(SnapshotRow):
    source_row: int
    name: Optional[str]
    place_id: Optional[str]
    state: Literal["AVAILABLE", "UNAVAILABLE", "UNKNOWN"]
    available_from: Optional[date]
    lease_id: str
    spec: HousingSpec
    rent_fen: Optional[NonNegativeInt]
    deposit_months: Optional[NonNegativeInt]
    prepay_months: Optional[NonNegativeInt]
    broker_fen: Optional[NonNegativeInt]
    utilities_fen: Optional[NonNegativeInt]
    utility_type: Optional[str]
    missing_fields: tuple[str, ...]


class Commute(SnapshotRow):
    record_id: str
    destination: str
    period: str
    direction: str
    symmetric: bool
    commute_min: Optional[NonNegativeInt]
    fare_fen: Optional[NonNegativeInt]

    @property
    def missing_fields(self) -> tuple[str, ...]:
        return tuple(k for k in ("commute_min", "fare_fen") if getattr(self, k) is None)


class Lease(SnapshotRow):
    lease_id: str
    clauses: tuple[tuple[str, str], ...]

    @property
    def missing_fields(self) -> tuple[str, ...]:
        return () if self.clauses else ("clauses",)


class Review(SnapshotRow):
    text: str


class Role(str, Enum):
    COORDINATOR = "Coordinator"
    SCOUT = "Scout"
    ANALYST = "Analyst"
    AUDITOR = "Auditor"


@lru_cache(maxsize=32)
def _validator(document: str, definition: str):
    schema = json.loads((PROTOCOL_DIR / f"{document}.schema.json").read_text(encoding="utf-8"))
    if definition:
        schema = {"$defs": schema["$defs"], "$ref": f"#/$defs/{definition}"}
    return Draft202012Validator(schema, format_checker=FormatChecker())


def check_payload(data: Record, definition: str, document: str = "protocol") -> None:
    error = next(_validator(document, definition).iter_errors(data), None)
    if error:
        raise ValueError(f"{definition or document} {error.json_path} 校验失败 ({error.validator})")


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    document: ClassVar[str] = "protocol"
    definition: ClassVar[str] = ""

    @model_validator(mode="after")
    def check_schema(self):
        check_payload(self.model_dump(mode="json", exclude_unset=True), self.definition, self.document)
        return self


class Budget(BaseModel):
    model_config = Contract.model_config
    monthly_fen: Optional[int] = None
    upfront_fen: Optional[int] = None

    @model_validator(mode="after")
    def check_amounts(self):
        if any(v is not None and v < 0 for v in (self.monthly_fen, self.upfront_fen)):
            raise ValueError("费用上限不能为负")
        return self


class Constraints(Contract):
    """字段缺省表示未知。输出保留显式 null，省略未设置字段。"""

    definition = "Constraints"
    home: Optional[Record] = None
    work: Optional[Record] = None
    budget: Optional[Budget] = None
    preferences: Optional[list[str]] = None
    visit: Optional[Record] = None
    routine: Optional[Record] = None
    places: Optional[list[str]] = None
    amenities: Optional[list[Record]] = None

    @model_validator(mode="after")
    def check_window(self):
        if self.visit:
            def instant(key):
                return datetime.fromisoformat(self.visit[key].replace("Z", "+00:00"))
            if instant("start") >= instant("return_by"):
                raise ValueError("返程截止时间必须晚于出发时间")
        return self


class Task(BaseModel):
    model_config = Contract.model_config
    goal: str
    constraints: Constraints
    evidence_refs: list[str]
    budget_left: Record
    input: Record


class Result(BaseModel):
    model_config = Contract.model_config
    status: Literal["COMPLETE", "PARTIAL", "FAILED", "BLOCKED"]
    summary: str
    evidence_refs: list[str]
    output: Optional[Record]
    request: Optional[Record]


class Message(Contract):
    """完整信封由宿主创建。角色只接收 Task、返回 Result。"""

    protocol_version: Literal["1.0"]
    session_id: str
    seq: int
    message_id: str
    task_id: Optional[str]
    constraint_version: int
    at: str
    type: Literal["TASK", "RESULT", "EVENT"]
    sender: str
    recipient: str
    reply_to: Optional[str]
    payload: Record

    @model_validator(mode="after")
    def check_task(self):
        if self.type == "TASK":
            Task.model_validate(self.payload)
        return self

    def check_reply(self, task: "Message") -> Result:
        if (task.type != "TASK" or self.type != "RESULT"
                or self.session_id != task.session_id or self.task_id != task.task_id
                or self.reply_to != task.message_id or self.sender != task.recipient
                or self.constraint_version != task.constraint_version or self.seq <= task.seq):
            raise ValueError("回复与任务不匹配")
        return Result.model_validate(self.payload)


class ToolCall(Contract):
    document = "tools"
    definition = "Call"
    call_id: str
    session_id: str
    task_id: str
    constraint_version: int
    role: str
    name: str
    args: Record

    @classmethod
    def allowed_names(cls, role: Role) -> set[str]:
        rules = _validator("tools", "Call").schema["$defs"]["Call"]["oneOf"]
        return {rule["properties"]["name"]["const"] for rule in rules
                if role.value in rule["properties"]["role"]["enum"]}

    def check_task(self, task: Message) -> None:
        if (task.type != "TASK" or self.session_id != task.session_id
                or self.task_id != task.task_id or self.role != task.recipient
                or self.constraint_version != task.constraint_version):
            raise ValueError("工具调用不属于当前任务")


class ToolResponse(Contract):
    document = "tools"
    definition = "Response"
    call_id: str
    status: Literal["OK", "EMPTY", "PARTIAL", "ERROR"]
    data: Optional[Record]
    evidence_refs: list[str]
    error: Optional[Record]

    def check_call(self, call: ToolCall) -> None:
        if self.call_id != call.call_id:
            raise ValueError("工具响应编号不匹配")


class RankingClaim(BaseModel):
    """宿主登记的当前判断。过期、已失效或未执行的判断不应传入。"""

    model_config = SnapshotRow.model_config
    state: Literal["VERIFIED", "REJECTED", "PENDING"]
    evidence_refs: list[str]
    reason: Optional[str] = None

    @model_validator(mode="after")
    def require_source(self):
        if not self.evidence_refs or not all(ref.strip() for ref in self.evidence_refs):
            raise ValueError("判断必须有可追溯依据")
        return self


class RankingCandidate(BaseModel):
    """宿主组装的单套评估快照，不能由管家自行填写。"""

    model_config = SnapshotRow.model_config
    session_id: str
    constraint_version: int
    listing: Listing
    spec_eval: Optional[RankingClaim] = None
    cost_eval: Optional[RankingClaim] = None
    risk_eval: Optional[RankingClaim] = None
    bill: Optional[Record] = None
    review: Optional[Record] = None
    commutes: tuple[Commute, ...] = ()
    trips: tuple[Record, ...] = ()
    lease_months: Optional[int] = None
    canonical_id: Optional[str] = None
    expires_at: Optional[AwareDatetime] = None

    @model_validator(mode="after")
    def check_ownership(self):
        key = self.listing.listing_id
        for record in (self.bill, self.review):
            if record is not None and record.get("listing_id") != key:
                raise ValueError("不得混用不同房源的结论")
        if self.review is not None:
            check_payload({"reviews": [self.review]}, "AuditorOutput")
        for trip in self.trips:
            if trip.get("listing_id", key) != key:
                raise ValueError("行程不属于当前房源")
            for item in trip.get("amenities", []):
                if (not isinstance(item, dict) or not isinstance(item.get("category"), str)
                        or type(item.get("stay_min")) is not int or item["stay_min"] < 0
                        or item.get("state") not in ("USABLE", "UNUSABLE", "UNKNOWN")):
                    raise ValueError("无效的配套核验记录")
        if any(row.listing_id != key or row.source_version != self.listing.source_version
               for row in self.commutes):
            raise ValueError("通勤记录与挂牌不匹配")
        return self
