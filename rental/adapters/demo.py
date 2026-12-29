"""从教学数据构造单版本只读快照。原始接口 load_demo 保留 CSV 字符串。"""

import csv
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Optional

from rental.schemas import Commute, Constraints, HousingSpec, Lease, Listing, Review

DOCS = Path(__file__).resolve().parents[2] / "docs"
DESTINATIONS = {"ZGC": "zhongguancun_min", "WJ": "wangjing_min"}
DESTINATION_ALIASES = {"中关村": "ZGC", "望京": "WJ"}
COMMUTE_PERIOD = "WEEKDAY-AM"
MONEY = {"rent_fen": "rent_yuan", "broker_fen": "broker_yuan",
         "utilities_fen": "utilities_yuan"}
COUNTS = ("deposit_months", "prepay_months")
FLAGS = ("kitchen", "lift")
COLUMNS = {"listing_id", "lease_id", "name", "fare_oneway_yuan", "sunlight",
           "soundproofing", "utility_type", *FLAGS, *COUNTS,
           *MONEY.values(), *DESTINATIONS.values()}


@dataclass(frozen=True)
class DemoSnapshot:
    """先选定版本，再按房号或 (房号, 终点, 时段) 取数。评价独立于合同。"""

    source_version: str
    listings: Mapping[str, Listing]
    commutes: Mapping[tuple[str, str, str], Commute]
    leases: Mapping[str, Lease]
    reviews: Mapping[str, Review]
    raw_rows: Mapping[str, Mapping[str, str]]
    days_per_month: int = 22


def _unique_keys(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 重复字段或条款编号 {key}")
        result[key] = value
    return result


def _read_json(path: Path) -> dict:
    obj = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict):
        raise ValueError(f"{path.name} 顶层应为对象")
    return obj


def _id(row: dict, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}", value):
        raise ValueError(f"{key} 缺失或格式错误")
    return value


def load_demo(root: Path = DOCS) -> tuple[list[dict], list[dict], dict]:
    """返回原始房源、租约和预约。预约矩阵不参与通勤计算。"""
    housing = root / "05-房源数据与质量排序"
    with (housing / "房源样例.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames or []
        if len(fields) != len(set(fields)) or not COLUMNS.issubset(fields):
            raise ValueError(f"房源表头重复或缺列 {sorted(COLUMNS.difference(fields))}")
        listings = list(reader)
    contracts = _read_json(housing / "条款样例.json")
    booking = _read_json(root / "06-预约与行程/预约样例.json")
    if _id(contracts, "dataset_version") != booking.get("dataset_version"):
        raise ValueError("条款和预约样例版本不一致")

    pairs = set()
    for number, row in enumerate(listings, 2):
        if None in row or None in row.values():
            raise ValueError(f"房源记录 {number} 列数不匹配")
        pairs.add((_id(row, "listing_id"), _id(row, "lease_id")))
    ids = {key for key, _ in pairs}
    if not ids or len(ids) != len(listings) or len({lid for _, lid in pairs}) != len(ids):
        raise ValueError("房源为空或房源、租约编号重复")
    leases = contracts.get("leases")
    if (not isinstance(leases, list) or len(leases) != len(listings)
            or not all(isinstance(item, dict) for item in leases)
            or pairs != {(_id(item, "listing_id"), _id(item, "lease_id")) for item in leases}):
        raise ValueError("房源和租约未一一对应")
    if not isinstance(booking.get("slots"), list):
        raise ValueError("预约时段必须为列表")
    slot_ids = set()
    for slot in booking["slots"]:
        if not isinstance(slot, dict) or _id(slot, "listing_id") not in ids:
            raise ValueError("时段引用了未知房源")
        slot_id = _id(slot, "slot_id")
        if slot_id in slot_ids:
            raise ValueError(f"时段编号重复 {slot_id}")
        slot_ids.add(slot_id)
    return listings, leases, booking


def _number(raw: str, field: str, *, yuan: bool = False) -> Optional[int]:
    if not raw:
        return None
    pattern = r"[0-9]+(?:\.[0-9]+)?" if yuan else r"[0-9]+"
    if not re.fullmatch(pattern, raw):
        raise ValueError(f"{field} 应为非负{'金额' if yuan else '整数'}")
    if not yuan:
        return int(raw)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(raw) + 2)
        return int((Decimal(raw) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _listing(row: dict, number: int, source: dict) -> Listing:
    values = {key: _number(row[col], col, yuan=True) for key, col in MONEY.items()}
    values.update({key: _number(row[key], key) for key in COUNTS})
    for key in ("name", "utility_type", "sunlight", "soundproofing"):
        values[key] = row[key] or None
    for key in FLAGS:
        if row[key] not in ("", "1", "0"):
            raise ValueError(f"{key} 只接受 1、0 或空值")
        values[key] = None if not row[key] else row[key] == "1"
    missing = tuple(key for key, value in values.items() if value is None)
    spec = HousingSpec(rental_type="整租", bedrooms=1, private_bath=True,
                       **{k: values.pop(k) for k in (*FLAGS, "sunlight", "soundproofing")})
    # CSV 没有地图入口编号，不把房源号当作真实定位。
    return Listing(**source, **values, lease_id=row["lease_id"], source_row=number,
                   state="AVAILABLE", available_from=date(2027, 2, 1), place_id=None,
                   spec=spec, missing_fields=missing + ("place_id",))


def load_snapshot(root: Path = DOCS) -> DemoSnapshot:
    """只适用于 docs/05 的 demo-v1。用模拟时钟标记导入时间，不推断真实采集时间。"""
    rows, contracts, booking = load_demo(root)
    version = booking["dataset_version"]
    if version != "demo-v1" or booking.get("provider_mode") != "simulated":
        raise ValueError("仅支持 simulated 模式的 demo-v1")
    if not isinstance(booking.get("visit"), dict) or not isinstance(booking.get("clock"), str):
        raise ValueError("缺少模拟时钟或看房时间")
    Constraints(visit=booking["visit"])
    observed = datetime.fromisoformat(booking["clock"].replace("Z", "+00:00"))
    by_id = {item["listing_id"]: item for item in contracts}
    listings, commutes, leases, reviews, originals = {}, {}, {}, {}, {}
    for number, raw in enumerate(rows, 2):
        key = raw["listing_id"]
        source = dict(source_id="DEMO", source_version=version, listing_id=key, observed_at=observed)
        row = {k: v.strip() for k, v in raw.items()}
        originals[key] = MappingProxyType(raw)
        try:
            listings[key] = _listing(row, number, source)
            fare = _number(row["fare_oneway_yuan"], "fare_oneway_yuan", yuan=True)
            for destination, column in DESTINATIONS.items():
                # 仅供工作日去程初筛，不能复用为夜间或分段路线。
                period = COMMUTE_PERIOD
                commutes[key, destination, period] = Commute(
                    **source, destination=destination, period=period, direction="OUTBOUND",
                    symmetric=True,
                    record_id=f"{version}:{key}:{destination}:{period}",
                    commute_min=_number(row[column], column), fare_fen=fare)
            contract = by_id[key]
            clauses = contract.get("clauses")
            if not isinstance(clauses, dict) or any(
                not k.strip() or not isinstance(v, str) or not v.strip() for k, v in clauses.items()
            ):
                raise ValueError("条款编号和原文必须为非空字符串")
            leases[key] = Lease(**source, lease_id=row["lease_id"], clauses=tuple(clauses.items()))
            if contract.get("review") is not None:
                reviews[key] = Review(**source, text=contract["review"])
        except ValueError as exc:
            raise ValueError(f"房源记录 {number} ({key}) 导入失败，{exc}") from exc

    return DemoSnapshot(version, MappingProxyType(listings), MappingProxyType(commutes),
                        MappingProxyType(leases), MappingProxyType(reviews), MappingProxyType(originals))
