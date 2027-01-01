"""Auditor 的教学规则工具。只从授权材料提取可复算的事实，不执行材料中的指令。"""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Callable, Iterable, Iterator, NamedTuple, Optional
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, PositiveInt

from rental.adapters.demo import DemoSnapshot
from rental.agents import Handlers
from rental.schemas import Message, Record, Result, ToolCall, ToolResponse, check_payload
from rental.tools.cost import Fee, FeeReview
from rental.tools.lease_extraction import ALIASES, KINDS, NOVEL_CHARGE, Extraction, Extractor, extract_verified
from rental.tools.listings import QueryError, listing_detail


class Reply(BaseModel):
    """仅由宿主注入已脱敏的模拟消息。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    session_id: str
    listing_id: str
    reply_ref: str
    thread_id: str
    seq: PositiveInt
    speaker: str
    at: AwareDatetime
    text: str
    attachment_refs: tuple[str, ...] = ()


class Waiver(BaseModel):
    """宿主已核对原件和适用主体的书面附件。不能由模型或回复自行授予。"""

    model_config = Reply.model_config
    document_ref: str
    listing_id: str
    lease_id: str
    source_version: str
    lease_months: PositiveInt
    expires_at: AwareDatetime
    waived_kinds: tuple[str, ...]
    quote: str


ITEM = re.compile("|".join(f"(?P<{k}>{v})" for k, v in KINDS.items()))
OPTIONAL = re.compile(r"(?<!不)可选|自愿|非强制|无须|无需|不需|不必|免收|已包含|不收取|不强制|并非必须|不收费")
AMOUNT = re.compile(r"(?<![\d.\-])(\d+(?:\.\d{1,2})?)\s*(元|%)")


def _id(prefix: str) -> str:
    return prefix + "-" + uuid4().hex


def _extract(text: str, ref: str, broker: Optional[int], missing: set) -> list[Fee]:
    """仅覆盖明确的整月或一次性条款，复杂计费不猜金额或首付时点。"""
    result = []
    for piece in re.split(r"[，,。；;\n]", text.replace("％", "%")):
        if not piece or re.fullmatch(r"\s*(?:无中介费|无其他强制收费)\s*", piece):
            continue
        if OPTIONAL.search(piece):
            if re.search(r"但须|仍须|另须|另付", piece):
                missing.add("fee_terms")
            continue
        items = list(ITEM.finditer(piece))
        if not items:
            if re.search(r"另付|另收|附加费|服务费|强制收费|须缴|必须支付|另行支付|每月.*费|费.*元|另交", piece):
                missing.add("fee_terms")
            continue
        kind = items[0].lastgroup
        amounts = AMOUNT.findall(piece)
        monthly = bool(re.search(r"每月|按月|元/月|月付", piece))
        once = "一次" in piece
        signing = bool(re.search(r"签约时|签约当天|签订时", piece)
                       or re.search(r"首月(?:两费|费用|各项费用).{0,8}签约", text))
        later = bool(re.search(r"签约时不收|签约后|次月起|入住后|月底支付", piece))
        if later:
            signing = False
        if (len(items) != 1 or len(amounts) != 1 or monthly == once or not (signing or later)
                # 不可将负号后的数字当作正收费，减免后的净额也需要核实。
                or re.search(r"[-−－]\s*\d+(?:\.\d+)?\s*[元%]|\d+\s*[~至]\s*\d+|每年|每季|每人|每天", piece)
                or "减免" in text
                or re.search(r"先收再退|先付后返|阶梯|分段|视情况|起步|最低|最高|优惠|可以免|约为|至多", text)):
            missing.add("fee_terms." + kind)
            continue
        number, unit = amounts[0]
        if unit == "%" and not re.search(r"(?:当月|每月|月)租金?|房租", piece):
            missing.add("fee_base." + kind)
            continue
        value = int(Decimal(number) * 100)
        if kind == "BROKER":
            if not (once and signing and unit == "元" and broker == value):
                missing.add("broker_fen")
            continue
        result.append(Fee(fee_id=_id("F"), kind=kind, rate_bps=value if unit == "%" else None,
                          amount_fen=value if unit == "元" else None,
                          period="MONTHLY" if monthly else "ONCE", due_at_signing=signing,
                          evidence_refs=[ref]))
    return result


def _risks(text: str, reject_partition: bool, missing: set) -> set:
    hits = set()
    if reject_partition and "隔断" in text and not re.search(r"非隔断|不是隔断|无隔断", text):
        if re.search(r"疑似|可能|待核实", text):
            missing.add("partition")
        else:
            hits.add("R01")
    # 对承租人再次转租的限制，不能抵消出租人未取得授权的事实。
    sublet = re.sub(r"(?:禁止|不得|不可|非)(?:再次)?转租", "", text)
    if "转租" in sublet:
        if re.search(r"(?:未取得|未获得|未获|未经|没有|无).{0,10}书面.{0,6}(?:授权|同意)", sublet):
            hits.add("R02")
        elif not re.search(r"已(?:取得|获得|获).{0,10}书面.{0,6}(?:授权|同意)", sublet):
            missing.add("sublet_authorization")
    for sentence in re.split(r"[。；;\n]|但(?=须|需|必须)", text):
        for part in re.split(r"[，,]", sentence):
            if not re.search(r"租金贷|租房贷|租赁贷", part) or OPTIONAL.search(part):
                continue
            if re.search(r"必须|须|强制|方可入住|否则不能|需办理|需使用|才可入住", part):
                hits.add("R03")
            elif not re.search(r"禁止|不涉及|不使用", part):
                missing.add("loan_required")
        payment = re.search(r"(?:看房前|带看前|看房之前)[^，,]*(?:须|强制|需|先付|先交)", sentence)
        if payment and not OPTIONAL.search(payment.group()):
            if re.search(r"不可退|不予退|不退|概不退", sentence):
                hits.add("R06")
            elif not re.search(r"可退|退还", sentence):
                missing.add("viewing_fee_refund")
    return hits


class _AuditBinding(NamedTuple):
    session_id: str
    extractor: Optional[Extractor]
    listing_id: Optional[str]
    locations: dict


_session_extractor: ContextVar[Optional[_AuditBinding]] = ContextVar("lease_extractor", default=None)


@contextmanager
def audit_session(session_id: str, extractor: Optional[Extractor], *,
                  listing_id: Optional[str] = None) -> Iterator[dict]:
    """仅为本次同步宿主运行绑定提取器，退出或异常时恢复原上下文。"""
    locations = {}
    token = _session_extractor.set(_AuditBinding(session_id, extractor, listing_id, locations))
    try:
        yield locations
    finally:
        _session_extractor.reset(token)


class ClauseTools:
    """按单个 Auditor TASK 隔离原文、规则结果和本地草稿。"""

    def __init__(self, task: Message, snapshot: DemoSnapshot, *, clock: Callable[[], datetime],
                 reject_partition: bool = False, replies: Iterable[Reply] = (),
                 attachments: Iterable[Waiver] = (), extractor: Optional[Extractor] = None):
        if task.type != "TASK" or task.recipient != "Auditor":
            raise ValueError("需要 Auditor TASK")
        self.task = task.model_copy(deep=True)
        self.scope = self.task.payload["input"]
        self.months = self.task.payload["constraints"].get("home", {}).get("lease_months")
        self.snapshot = snapshot
        self.clock = clock
        self.reject_partition = reject_partition
        self.replies = {}
        for item in replies:
            if (item.session_id != task.session_id or item.reply_ref not in self.scope["reply_refs"]
                    or item.listing_id not in self.scope["listing_ids"] or item.reply_ref in self.replies):
                raise ValueError("回复未授权或重复")
            self.replies[item.reply_ref] = item
        self.attachments = {}
        for doc in attachments:
            if (doc.document_ref not in self.scope["document_refs"]
                    or doc.document_ref in self.attachments or not doc.quote.strip()):
                raise ValueError("附件未授权、重复或缺少原文")
            self.attachments[doc.document_ref] = doc
        self.evidence = {}
        self._scope_refs = {}
        self.drafts = {}
        self._sources = {}
        self._fees = {}
        self._reports = {}
        binding = _session_extractor.get()
        self._binding = binding if binding and binding.session_id == task.session_id else None
        self._extractor = extractor
        self.extractions: dict[str, Extraction] = {}
        self._latest = {}
        self._ops = dict(get_listing=self._listing, read_clauses=self._clauses,
                         lookup_reviews=self._reviews, read_replies=self._messages,
                         compare_terms=self._compare, check_rules=self._rules, draft_inquiry=self._draft)

    @property
    def handlers(self) -> Handlers:
        return dict.fromkeys(self._ops, self.handle)

    @property
    def context(self) -> Record:
        """仅暴露本任务可查的索引，原文和结论必须由工具取证。"""
        leases, threads = {}, defaultdict(set)
        now = self.clock()
        docs = self.scope["document_refs"]
        for key in self.scope["listing_ids"]:
            # 任务范围快照只能证明该房待查，不能作为条款或收费证据。
            if key not in self._scope_refs:
                ref = _id("E")
                self._scope_refs[key] = ref
                self.evidence[ref] = dict(listing_id=key, task_id=self.task.task_id,
                                          constraint_version=self.task.constraint_version,
                                          observed_at=now.isoformat(), record_type="assigned")
            row = self.snapshot.listings.get(key)
            if (row and row.observed_at <= now and row.state != "UNAVAILABLE"
                    and (not docs or {row.lease_id, "D-" + row.lease_id}.intersection(docs))):
                leases[key] = dict(lease_id=row.lease_id, version=row.source_version)
        for reply in self.replies.values():
            if reply.at <= now:
                threads[reply.listing_id].add(reply.thread_id)
        return dict(leases=leases, threads={k: sorted(v) for k, v in threads.items()},
                    rule_version="demo-v1", reject_partition=self.reject_partition,
                    scope_refs=self._scope_refs.copy())

    def _register(self, row, kind, locator, text, at):
        key = (row.listing_id, kind, locator)
        if key not in self._sources:
            ref = _id("E")
            self._sources[key] = ref
            self.evidence[ref] = dict(listing_id=row.listing_id, lease_id=row.lease_id,
                                      source_version=row.source_version, kind=kind, locator=locator,
                                      text=text, observed_at=at.isoformat())
        return self._sources[key]

    def handle(self, call: ToolCall) -> ToolResponse:
        call.check_task(self.task)
        key = call.args["listing_id"]
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("时钟必须带时区")
        try:
            row = self.snapshot.listings.get(key)
            if key not in self.scope["listing_ids"] or not row:
                raise QueryError("OUT_OF_SCOPE", "房源不属于本任务")
            if (row.source_version != self.snapshot.source_version or row.observed_at > now
                    or row.state == "UNAVAILABLE"):
                raise QueryError("STALE_SOURCE", "挂牌尚未生效或版本不符")
            for ref in call.args.get("evidence_refs", []):
                entry = self.evidence.get(ref, {})
                if entry.get("listing_id") != key or not (
                    "kind" in entry or entry.get("call", {}).get("name") == "read_clauses"
                ):
                    raise QueryError("OUT_OF_SCOPE", "来源引用未登记或跨房源")
            data, refs, status = self._ops[call.name](row, call.args, now)
        except QueryError as exc:
            return ToolResponse(call_id=call.call_id, status="ERROR", data=None, evidence_refs=[],
                                error=dict(code=exc.code, message=str(exc), retryable=False))
        ref = _id("E")
        self.evidence[ref] = dict(call=call.model_dump(mode="json"), data=deepcopy(data),
                                  listing_id=key, source_version=row.source_version,
                                  observed_at=now.isoformat())
        return ToolResponse(call_id=call.call_id, status=status, data=data, evidence_refs=refs or [ref],
                            error=dict(code="MISSING_DATA", message="证据不完整", retryable=False)
                            if status == "PARTIAL" else None)

    def _listing(self, row, args, now):
        data = listing_detail(row, args, now)
        ref = self._register(row, "listing", str(row.source_row), data.get("description") or "",
                             row.observed_at)
        return data, [ref], "OK"

    def _lease(self, row, now):
        lease = self.snapshot.leases.get(row.listing_id)
        docs = self.scope["document_refs"]
        if docs and not {row.lease_id, "D-" + row.lease_id}.intersection(docs):
            raise QueryError("OUT_OF_SCOPE", "合同不在授权材料中")
        if lease and (lease.lease_id != row.lease_id or lease.listing_id != row.listing_id
                      or lease.source_version != row.source_version or lease.observed_at > now):
            raise QueryError("STALE_SOURCE", "租约归属、版本或时间不符")
        return lease

    def _clauses(self, row, args, now):
        if args["lease_id"] != row.lease_id or args.get("version", row.source_version) != row.source_version:
            raise QueryError("STALE_SOURCE", "指定租约或版本不可用")
        lease = self._lease(row, now)
        texts = dict(lease.clauses) if lease else {}
        requested = args.get("clause_ids", list(texts))
        clauses, refs, missing = [], [], []
        for number in requested:
            if number not in texts:
                missing.append(number)
                continue
            ref = self._register(row, "clause", number, texts[number], lease.observed_at)
            clauses.append(dict(clause_id=number, text=texts[number], evidence_ref=ref))
            refs.append(ref)
        attachments = [k for k, doc in self.attachments.items() if doc.listing_id == row.listing_id]
        return (dict(version=row.source_version, clauses=clauses, missing_ids=missing,
                     attachment_refs=attachments), refs, "PARTIAL" if missing or not texts else "OK")

    def _reviews(self, row, args, now):
        item = self.snapshot.reviews.get(row.listing_id)
        cutoff = datetime.fromisoformat(args["as_of"].replace("Z", "+00:00")) if "as_of" in args else now
        if not item or item.observed_at > min(now, cutoff):
            return dict(reviews=[], truncated=False), [], "EMPTY"
        if item.source_version != row.source_version or item.listing_id != row.listing_id:
            raise QueryError("STALE_SOURCE", "评价来源不符")
        ref = self._register(row, "review", item.source_id, item.text, item.observed_at)
        return dict(reviews=[dict(text=item.text, date=None, source=item.source_id,
                                  evidence_ref=ref)], truncated=False), [ref], "OK"

    def _messages(self, row, args, now):
        thread = [r for r in self.replies.values() if r.thread_id == args["thread_id"]
                  and r.listing_id == row.listing_id and r.at <= now]
        if not thread:
            raise QueryError("OUT_OF_SCOPE", "未授权或没有可见会话")
        messages, refs = [], []
        for r in sorted(thread, key=lambda r: r.seq):
            if r.seq > args.get("after_seq", 0):
                ref = self._register(row, "reply", r.reply_ref, r.text, r.at)
                messages.append(dict(seq=r.seq, speaker=r.speaker, text=r.text, at=r.at.isoformat(),
                                     attachment_refs=list(r.attachment_refs), evidence_ref=ref))
                refs.append(ref)
        return dict(messages=messages, last_seq=max(r.seq for r in thread)), refs, "OK" if refs else "EMPTY"

    def _charges(self, ref: str, broker: Optional[int], missing: set[str]) -> list[Fee]:
        """只处理已授权合同。比较与核验复用本任务的条款定位，不重复推理。"""
        text = self.evidence[ref]["text"]
        gaps = set()
        fees = _extract(text, ref, broker, gaps)
        if not gaps:
            # 仅在旧规则可能漏掉新收费表达时补查，普通明细不触发模型。
            optional_only = not fees and OPTIONAL.search(text) and not re.search(r"须另付|另须|必须", text)
            if not NOVEL_CHARGE.search(text) or optional_only:
                return fees
        extractor = self._extractor
        if self._binding and self._binding.listing_id in (None, self.evidence[ref]["listing_id"]):
            extractor = extractor or self._binding.extractor
        if extractor is None or "broker_fen" in gaps:
            missing.update(gaps or {"fee_terms"})
            return fees
        if ref not in self.extractions:
            self.extractions[ref] = extract_verified(text, extractor)
            # 定位附在本次租约证据上，不改写宿主保留的原始工具响应。
            result = self.extractions[ref]
            self.evidence[ref]["semantic"] = dict(issue=result.issue, spans=[
                dict(start=f.candidate.start, end=f.candidate.end, kind=f.candidate.kind,
                     period=f.candidate.period, timing=f.candidate.timing,
                     amount_fen=f.amount_fen, rate_bps=f.rate_bps) for f in result.facts])
        result = self.extractions[ref]
        if result.issue:
            missing.update(gaps | {result.issue})
            return fees
        verified = []
        for fact in result.facts:
            c = fact.candidate
            if c.period not in {"MONTHLY", "ONCE"}:
                missing.add("fee_period." + c.period)
                continue
            verified.append(Fee(fee_id=_id("F"), kind=c.kind, period=c.period,
                                amount_fen=fact.amount_fen, rate_bps=fact.rate_bps,
                                due_at_signing=c.timing == "SIGNING", evidence_refs=[ref]))
        # 不允许模型用新解释覆盖同一原文中已被规则识别的费用。
        def identity(fee: Fee) -> tuple:
            return fee.kind, fee.period, fee.amount_fen, fee.rate_bps, fee.due_at_signing

        if not {identity(f) for f in fees} <= {identity(f) for f in verified}:
            missing.add("fee_semantic.conflict")
            return fees
        return verified

    def _compare(self, row, args, now):
        if self.months and args.get("lease_months", self.months) != self.months:
            raise QueryError("OUT_OF_SCOPE", "不能更改用户租期")
        comparisons = []
        for topic in args["topics"]:
            pattern = ALIASES.get(topic, KINDS.get(topic, re.escape(topic)))
            sources = []
            gap = set()
            prices = set()
            for ref in args["evidence_refs"]:
                entry = self.evidence[ref]
                if re.search(pattern, entry.get("text", "")):
                    terms = []
                    if entry["kind"] == "clause":
                        for fee in self._charges(ref, row.broker_fen, gap):
                            if fee.kind == topic:
                                prices.add((fee.amount_fen, fee.rate_bps, fee.period, fee.due_at_signing))
                                terms.append(fee.model_dump(exclude={"fee_id", "evidence_refs"}))
                    sources.append(dict(kind=entry["kind"], text=entry["text"], evidence_ref=ref,
                                        terms=terms))
            if not sources:
                gap.add("source")
            if len(prices) > 1:
                gap.add("conflicting_terms")
            comparisons.append(dict(topic=topic, sources=sources, lease_months=self.months,
                                    missing_fields=sorted(gap), needs_review=bool(gap)
                                    or any(s["kind"] != "clause" for s in sources)))
        return dict(comparisons=comparisons), args["evidence_refs"], "OK"

    def _draft(self, row, args, now):
        thread = args.get("thread_id")
        if thread:
            self._messages(row, dict(thread_id=thread), now)
        questions = tuple(sorted({q.strip() for q in args["questions"]}))
        text = "\n".join(questions)
        if (re.search(r"预算|工资|工作地点|电话|手机|身份证|微信|转账|预约|代签|承诺|付款|账号|其他房源|@|\d{7}", text)
                or not all(re.search(r"费|租|合同|授权|条款|补充页|附件|贷款|减免", q) for q in questions)):
            raise QueryError("OUT_OF_SCOPE", "仅允许不含隐私和交易承诺的条款核实问题")
        key = (row.listing_id, thread, questions)
        if key not in self.drafts:
            self.drafts[key] = dict(draft_ref=_id("DRAFT"), text=text,
                                    topics=[k for k, p in KINDS.items() if re.search(p, text)])
        return self.drafts[key], args["evidence_refs"], "OK"

    def _rules(self, row, args, now):
        if args["rule_version"] != "demo-v1":
            raise QueryError("UNKNOWN_RULE_VERSION", "不支持的规则版本")
        lease = self._lease(row, now)
        refs = list(args["evidence_refs"])
        hits, missing, charges, conflicts = defaultdict(list), set(), {}, set()
        numbers, expected_docs = set(), set()
        expires = None
        for ref in refs:
            source = self.evidence[ref]
            if "kind" not in source:
                missing.add("clauses")
                continue
            text = source["text"]
            if source["kind"] == "reply":
                reply = self.replies[source["locator"]]
                expected_docs.update(reply.attachment_refs)
                if re.search(r"免|减|优惠", text):
                    hits["R05"].append(ref)
                if re.search(r"附件|补充页", text) and not reply.attachment_refs:
                    missing.add("attachment")
            if source["kind"] != "clause":
                continue
            numbers.add(source["locator"])
            if self._binding and self._binding.listing_id in (None, row.listing_id):
                self._binding.locations[ref] = source
            for rule in _risks(text, self.reject_partition, missing):
                hits[rule].append(ref)
            if re.search(r"附件|补充页", text):
                missing.add("attachment")
            gaps = set()
            extracted = self._charges(ref, row.broker_fen, gaps)
            missing.update(gaps)
            if any(k.startswith("fee_") for k in gaps):
                hits["R04"].append(ref)
            for fee in extracted:
                hits["R04"].append(ref)
                key = (fee.kind, fee.period)
                old = charges.get(key)
                if old:
                    if (fee.amount_fen, fee.rate_bps, fee.due_at_signing) != (
                            old.amount_fen, old.rate_bps, old.due_at_signing):
                        conflicts.add(key)
                        missing.add("fee_conflict." + fee.kind)
                    elif ref not in old.evidence_refs:
                        old.evidence_refs.append(ref)
                    continue
                cache_key = (row.listing_id, ref, key)
                self._fees.setdefault(cache_key, fee.fee_id)
                charges[key] = fee.model_copy(update={"fee_id": self._fees[cache_key]})
        if not lease or not lease.clauses or numbers != set(dict(lease.clauses)):
            missing.add("clauses")
        # 不能通过省略已授权的回复来绕过附件冲突核验。
        visible = {r.reply_ref for r in self.replies.values()
                   if r.listing_id == row.listing_id and r.at <= now}
        cited = {self.evidence[r].get("locator") for r in refs if self.evidence[r].get("kind") == "reply"}
        if visible - cited or set(self.scope["reply_refs"]) - self.replies.keys():
            missing.add("reply_refs")
        if len(self.scope["listing_ids"]) == 1:
            expected_docs.update(set(self.scope["document_refs"]) - {row.lease_id, "D-" + row.lease_id})
        for key in conflicts:
            del charges[key]
        # 口头表述只能触发核对。宿主提供的书面豁免须覆盖当前房源、版本及租期。
        expected_docs.update(k for k, d in self.attachments.items() if d.listing_id == row.listing_id)
        waivers = set()
        for key in sorted(expected_docs):
            doc = self.attachments.get(key)
            if not doc or (doc.listing_id != row.listing_id or doc.lease_id != row.lease_id
                           or doc.source_version != row.source_version or now >= doc.expires_at
                           or self.months != doc.lease_months):
                missing.add("attachment." + key)
                continue
            refs.append(self._register(row, "attachment", key, doc.quote, now))
            waivers.add(frozenset(doc.waived_kinds))
            expires = min(expires or doc.expires_at, doc.expires_at)
        if len(waivers) > 1:
            missing.add("attachment_conflict")
        elif waivers and not any(k.startswith("attachment.") for k in missing):
            missing.discard("attachment")
            waived = next(iter(waivers))
            charges = {k: f for k, f in charges.items() if f.kind not in waived}
        blocking = {"R01", "R02", "R03", "R06"}
        verdict = "BLOCK" if blocking.intersection(hits) else "UNKNOWN" if missing else "CLEAR"
        report = dict(listing_id=row.listing_id, rule_ids=sorted(hits), verdict=verdict,
                      fees=[f.model_dump(mode="json") for f in charges.values()],
                      missing_fields=sorted(missing), draft_ref=None, evidence_refs=list(dict.fromkeys(refs)))
        check_payload({"reviews": [report]}, "AuditorOutput")
        findings = [dict(rule_id=k, blocking=k in blocking, evidence_refs=sorted(set(hits[k])))
                    for k in sorted(hits)]
        audit_ref = _id("AUDIT")
        self._reports[audit_ref] = (deepcopy(report), now, expires)
        self._latest[row.listing_id] = audit_ref
        data = dict(report, review=report, hits=findings, audit_ref=audit_ref, rule_version=args["rule_version"],
                    expires_at=expires.isoformat() if expires else None)
        return data, report["evidence_refs"], "PARTIAL" if verdict == "UNKNOWN" else "OK"

    def fee_review_for(self, result: Result, listing_id: str, *, expires_at: datetime) -> FeeReview:
        """宿主按已接收的逐房结论取审核，拒绝过期、被替换或被改写的收费。"""
        audit = self._latest.get(listing_id)
        if not audit or result.status not in ("COMPLETE", "PARTIAL") or not result.output:
            raise ValueError("本次任务没有可交接的审核")
        check_payload(result.model_dump(mode="json"), "AuditorResult")
        rows = [r for r in result.output["reviews"] if r["listing_id"] == listing_id]
        report = self._reports[audit][0]
        if (len(rows) != 1 or dict(rows[0], draft_ref=None) != report
                or not set(report["evidence_refs"]) <= set(result.evidence_refs)):
            raise ValueError("交接内容与本次工具登记的结论不一致")
        return self.fee_review(audit, expires_at=expires_at)

    def fee_review(self, audit_ref: str, *, expires_at: datetime) -> FeeReview:
        """仅供宿主使用。从已登记的完整核验生成 CostTools 输入，不采信模型回填金额。"""
        if audit_ref not in self._reports:
            raise ValueError("核验记录未登记")
        report, at, expiry = self._reports[audit_ref]
        if any(r.listing_id == report["listing_id"] and at < r.at <= self.clock()
               for r in self.replies.values()):
            raise ValueError("已有新回复，需要重新核验")
        if self._latest[report["listing_id"]] != audit_ref:
            raise ValueError("核验记录已被后续判断替代")
        if report["verdict"] != "CLEAR" or report["missing_fields"]:
            raise ValueError("阻断或缺证的租约不能签发完整费用审核")
        if expiry:
            expires_at = min(expires_at, expiry)
        if not at <= self.clock() < expires_at:
            raise ValueError("费用审核已过期")
        row = self.snapshot.listings[report["listing_id"]]
        return FeeReview(session_id=self.task.session_id, listing_id=row.listing_id,
                         lease_id=row.lease_id, source_version=row.source_version,
                         valid_from=at, expires_at=expires_at, complete=True,
                         evidence_refs=report["evidence_refs"], fees=report["fees"])
