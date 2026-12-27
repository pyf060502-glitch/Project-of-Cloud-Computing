"""从仓库中的教学样例读取输入，不加载联调答案。"""

import csv
import json
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"


def load_demo(root: Path = DOCS):
    housing = root / "05-房源数据与质量排序"
    with (housing / "房源样例.csv").open(encoding="utf-8-sig", newline="") as stream:
        listings = list(csv.DictReader(stream))
    contracts = json.loads((housing / "条款样例.json").read_text(encoding="utf-8"))
    booking = json.loads((root / "06-预约与行程/预约样例.json").read_text(encoding="utf-8"))
    if contracts["dataset_version"] != booking["dataset_version"]:
        raise ValueError("条款和预约样例版本不一致")

    ids = {row["listing_id"] for row in listings}
    if not ids or "" in ids or len(ids) != len(listings):
        raise ValueError("房源编号缺失或重复")
    leases = contracts["leases"]
    pairs = {(row["listing_id"], row["lease_id"]) for row in listings}
    if len(leases) != len(listings) or pairs != {
        (row["listing_id"], row["lease_id"]) for row in leases
    }:
        raise ValueError("房源和租约未一一对应")
    for slot in booking["slots"]:
        if slot["listing_id"] not in ids:
            raise ValueError(f"时段 {slot['slot_id']} 引用了未知房源")
    return listings, leases, booking
