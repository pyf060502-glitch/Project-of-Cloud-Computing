"""房源导入暂存、版本去重与人工确认后的只读业务快照。

python -m rental.tools.listing_import "月租2800，押一付三，地铁步行十分钟，另收管理费"
命令只预览脱敏广告，不自动确认。宿主以 ListingInbox.add 登记来源，
检查 draft 后用 publish 提交确认记录。每次发布使用独立版本，不覆盖教学数据。
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Iterable

from rental.adapters.demo import DemoSnapshot
from rental.schemas import Commute, HousingSpec, Lease, Listing
from rental.tools.clauses import _extract
from rental.tools.listing_extraction import Draft, ListingExtractor, parse_listing
from rental.tools.listings import Advertisement


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", value):
        raise ValueError("标识应为 1 至 32 位字母、数字、点、横线或下划线")
    return value


@dataclass(frozen=True)
class Record:
    source_id: str
    external_id: str
    revision: int
    observed_at: datetime
    draft: Draft

    @property
    def listing_id(self) -> str:
        return f"{self.source_id}:{self.external_id}"


@dataclass(frozen=True)
class Confirmation:
    """仅由宿主在人工核对完整广告和原文后创建。unit_id 是已核实的同一房屋编号。"""

    record: Record
    area_id: str
    lease_id: str
    expires: datetime
    place_id: str | None = None
    unit_id: str | None = None
    availability: str = "UNKNOWN"
    clauses: tuple[tuple[str, str], ...] = ()
    extra_fees_checked: bool = False
    commutes: tuple[Commute, ...] = ()


@dataclass(frozen=True)
class Inventory:
    snapshot: DemoSnapshot
    ads: tuple[Advertisement, ...]
    origins: tuple[Record, ...]


def _check_extras(c: Confirmation) -> None:
    """广告金额仅用于比对。实际计费仍须 Auditor 核查完整租约并签发收费证据。"""
    fields = c.record.draft.fields
    advertised = {kind: fields[name] for kind, name in
                  (("PROPERTY", "property_fen"), ("MANAGEMENT", "management_fen"))
                  if fields.get(name)}
    if not advertised:
        return
    if c.extra_fees_checked is not True or not c.clauses:
        raise ValueError("物业费和管理费需要独立合同依据并确认计费口径")
    amounts = {kind: set() for kind in advertised}
    for number, text in c.clauses:
        for fee in _extract(text, number, fields.get("broker_fen"), set()):
            if fee.kind in amounts and fee.period == "MONTHLY":
                amounts[fee.kind].add(fee.amount_fen)
    if any(amounts[kind] != {price} for kind, price in advertised.items()):
        raise ValueError("广告费用未能与明确的合同月费逐项匹配，请核实后再导入")


class ListingInbox:
    """以渠道和外部编号区分挂牌。相似性只作提醒，历史修订仍可回查。"""

    def __init__(self):
        self._history: dict[str, list[Record]] = {}
        self._versions: set[str] = set()

    def add(self, source_id: str, external_id: str, text: str, observed_at: datetime,
            *, extractor: ListingExtractor | None = None) -> Record:
        key = f"{_identifier(source_id)}:{_identifier(external_id)}"
        if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
            raise ValueError("采集时间必须有时区")
        history = self._history.get(key, [])
        if history:
            if history[-1].draft.text == text:
                return history[-1]
            if observed_at <= history[-1].observed_at:
                raise ValueError("拒绝同一时刻的冲突版本或迟到更新")
        record = Record(source_id, external_id, len(history) + 1, observed_at,
                        parse_listing(text, extractor=extractor))
        self._history.setdefault(key, []).append(record)
        return record

    def history(self, listing_id: str) -> tuple[Record, ...]:
        return tuple(self._history.get(listing_id, ()))

    def possible_duplicates(self, record: Record) -> dict[str, tuple[str, ...]]:
        """返回相似挂牌及有分歧的字段。没有单元凭证时绝不自动合并。"""
        result = {}
        a = record.draft.fields
        for key, history in self._history.items():
            if key == record.listing_id:
                continue
            other = history[-1].draft
            b = other.fields
            same_text = "".join(record.draft.text.split()) == "".join(other.text.split())
            if same_text or (a.get("location") and a["location"] == b.get("location") and
                             any(k in a and a[k] == b.get(k) for k in ("bedrooms", "rent_fen"))):
                result[key] = tuple(sorted(k for k in a.keys() & b.keys() if a[k] != b[k]))
        return result

    def publish(self, version: str, confirmed: Iterable[Confirmation]) -> Inventory:
        """全批校验通过后才返回。补充条款和票价必须独立提供，不从广告生成。"""
        _identifier(version)
        if version in self._versions:
            raise ValueError("快照版本已使用")
        listings, leases, commutes, raw, units = {}, {}, {}, {}, {}
        ads, origins = [], []
        for index, c in enumerate(confirmed, 1):
            r = c.record
            key = r.listing_id
            if key in listings or not self.history(key) or self.history(key)[-1] is not r:
                raise ValueError("只允许本次登记的最新挂牌，且不可重复")
            if c.expires.utcoffset() is None or c.expires <= r.observed_at:
                raise ValueError("无效挂牌有效期")
            _identifier(c.lease_id)
            _identifier(c.area_id)
            if c.place_id is not None:
                _identifier(c.place_id)
            if any(row.lease_id == c.lease_id for row in listings.values()):
                raise ValueError("租约编号重复")
            d, fields = r.draft, r.draft.fields
            if d.conflicts or d.uncertain or any(k not in fields for k in
                    ("rental_type", "bedrooms", "private_bath", "rent_fen")):
                raise ValueError("请先解决冲突、歧义并补齐租型、卧室数、卫浴及月租")
            if c.availability == "AVAILABLE" and "available_from" not in fields:
                raise ValueError("在租需提供可入住日")
            unit = _identifier(c.unit_id) if c.unit_id is not None else key
            for previous in units.get(unit, ()):
                a = previous.record.draft.fields
                if (any(fields[k] != a[k] for k in fields.keys() & a.keys())
                        or c.place_id != previous.place_id or c.availability != previous.availability):
                    raise ValueError("同一房屋的跨来源信息冲突，需先复核")
            units.setdefault(unit, []).append(c)
            meta = dict(listing_id=key, source_id=r.source_id, source_version=version,
                        observed_at=r.observed_at)
            spec = {k: fields.get(k) for k in HousingSpec.model_fields}
            attrs = {k: fields.get(k) for k in ("rent_fen", "prepay_months", "deposit_months",
                                                 "broker_fen", "utilities_fen", "available_from")}
            attrs.update(name=fields.get("location"), place_id=c.place_id, utility_type=None)
            missing = tuple(k for k, v in {**spec, **attrs}.items() if v is None)
            listing = Listing(**meta, **attrs, source_row=index, lease_id=c.lease_id,
                              state=c.availability, spec=HousingSpec(**spec), missing_fields=missing)
            listings[key] = listing
            ads.append(Advertisement(listing, c.area_id, unit, c.expires, {}))
            origins.append(r)
            raw[key] = MappingProxyType(dict(listing_id=key, lease_id=c.lease_id, text=d.text,
                                             revision=str(r.revision), external_id=r.external_id))
            if c.clauses:
                lease = Lease(**meta, lease_id=c.lease_id, clauses=c.clauses)
                if len(dict(c.clauses)) != len(c.clauses) or any(
                        not number.strip() or not text.strip() for number, text in c.clauses):
                    raise ValueError("合同编号重复或条文为空")
                leases[key] = lease
            _check_extras(c)
            for fare in c.commutes:
                route = (key, fare.destination, fare.period)
                if (fare.listing_id != key or fare.source_version != version or not c.place_id
                        or route in commutes or fare.observed_at >= c.expires
                        or any(other.record_id == fare.record_id for other in commutes.values())):
                    raise ValueError("票价归属、版本、时间或路线重复异常")
                commutes[route] = fare
        if not listings:
            raise ValueError("没有已确认房源")
        snapshot = DemoSnapshot(version, MappingProxyType(listings), MappingProxyType(commutes),
                                MappingProxyType(leases), MappingProxyType({}), MappingProxyType(raw))
        self._versions.add(version)
        return Inventory(snapshot, tuple(ads), tuple(origins))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="离线预览脱敏广告，不写入教学数据")
    parser.add_argument("text")
    try:
        draft = parse_listing(parser.parse_args().text)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(dict(status="待确认", fields=dict(draft.fields), missing=draft.missing,
                          conflicts=draft.conflicts, uncertain=draft.uncertain,
                          evidence=[asdict(item) for item in draft.evidence]), default=str,
                     ensure_ascii=False, indent=2))
