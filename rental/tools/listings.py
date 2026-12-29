"""绑定单个 Scout 任务的离线只读工具。每个任务独立保存游标和查询证据。"""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Optional
from uuid import uuid4

from rental.adapters.demo import DemoSnapshot
from rental.agents import Handlers
from rental.schemas import HousingSpec, Listing, Message, PROTOCOL_DIR, ToolCall, ToolResponse


@dataclass(frozen=True)
class Advertisement:
    listing: Listing
    area: str
    unit: str
    expires: datetime
    distances_m: dict[str, int]


def demo_ads(snapshot: DemoSnapshot) -> list[Advertisement]:
    """H 系列只有一个模拟检索区，无站点距离。一天有效期仅用于离线演示。"""
    return [Advertisement(row, "Z1", row.listing_id, row.observed_at + timedelta(days=1), {})
            for row in snapshot.listings.values()]


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _night_ads(data: dict) -> list[Advertisement]:
    ads = []
    for number, item in enumerate(data["listings"], 1):
        listing = Listing(
            listing_id=item["id"], source_id=item["source"], source_version=data["version"],
            observed_at=_instant(data["observed_at"]), source_row=number,
            place_id=item["place"], name=item["name"], lease_id=item["unit"],
            rent_fen=item["rent_fen"], available_from=date(2027, 2, 1), state="AVAILABLE",
            spec=HousingSpec(rental_type="整租", bedrooms=1, private_bath=True,
                             kitchen=None, lift=None, sunlight=None, soundproofing=None),
            broker_fen=None, utilities_fen=None, utility_type=None,
            deposit_months=None, prepay_months=None,
            missing_fields=("kitchen", "lift", "sunlight", "soundproofing", "deposit_months",
                            "prepay_months", "broker_fen", "utilities_fen", "utility_type"))
        ads.append(Advertisement(listing, data["area_id"], item["unit"],
                                 _instant(item.get("expires_at", data["expires_at"])),
                                 item["distances_m"]))
    return ads


class QueryError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _matches(row: Listing, filters: dict) -> bool:
    """未知值保留给复核。预算在此仅作租金下界检查。"""
    for key in ("rental_type", "bedrooms", "private_bath"):
        value = getattr(row.spec, key)
        if key in filters and value is not None and filters[key] != value:
            return False
    cap = filters.get("rent_max_fen")
    if cap is not None and row.rent_fen is not None and row.rent_fen > cap:
        return False
    move = filters.get("move_in")
    return not (move and row.available_from and row.available_from > date.fromisoformat(move))


def listing_detail(row: Listing, args: dict, now: datetime) -> dict:
    if row.state == "UNAVAILABLE" or row.observed_at > now:
        raise QueryError("STALE_SOURCE", "挂牌已下架或尚未生效")
    base = {"listing_id", "source_id", "source_version", "place_id", "rent_fen",
            "spec", "lease_id", "observed_at", "name"}
    fields = set(args.get("fields", []))
    if fields - base - {"deposit_months", "prepay_months", "broker_fen", "utilities_fen",
                       "description", "landlord_type", "utility_type", "available_from", "lease_months",
                       "missing_fields"}:
        raise QueryError("INVALID_ARGUMENT", "不支持的房源字段")
    data = row.model_dump(mode="json", include=base | (fields - {"missing_fields"}))
    fields.discard("missing_fields")
    for key in fields:
        data.setdefault(key, None)
    data["missing_fields"] = sorted({k for k, v in data.items() if v is None}
                                    | {k for k, v in data["spec"].items() if v is None})
    return data


class ScoutTools:
    """宿主传入已授权的任务与时钟。实例只在该派发内复用。"""

    def __init__(self, task: Message, ads: Iterable[Advertisement], *,
                 clock: Callable[[], datetime], geography: Optional[dict] = None):
        if task.type != "TASK" or task.recipient != "Scout":
            raise ValueError("需要 Scout TASK")
        self.task = task.model_copy(deep=True)
        self.clock = clock
        self.geo = geography or {}
        scope = task.payload["input"]
        self.areas = set(scope["area_ids"])
        self.sources = set(scope["source_ids"])
        rows = list(ads)
        self.versions = sorted({ad.listing.source_version for ad in rows})
        self.coverage = {(ad.area, ad.listing.source_id) for ad in rows}
        self.stations = {stop for ad in rows if ad.area in self.areas
                         and ad.listing.source_id in self.sources for stop in ad.distances_m}
        excluded = {ad.unit for ad in rows if ad.listing.listing_id in scope["exclude_ids"]}
        self.ads = {}
        for ad in rows:
            row = ad.listing
            if ad.area in self.areas and row.source_id in self.sources and ad.unit not in excluded:
                if row.listing_id in self.ads:
                    raise ValueError("重复挂牌编号")
                self.ads[row.listing_id] = ad
        constraints = task.payload["constraints"]
        self.hard = dict(constraints.get("home", {}))
        self.hard["rent_max_fen"] = constraints.get("budget", {}).get("monthly_fen")
        self.evidence = {}
        self._pages = {}
        self._operations = {
            "search_listings": self._search, "get_listing": self._detail,
            "deduplicate": self._groups, "check_availability": self._availability,
            "resolve_place": self._places, "find_stops": self._stops,
        }

    @classmethod
    def night(cls, task: Message, *, clock: Callable[[], datetime]) -> "ScoutTools":
        path = PROTOCOL_DIR.parent / "02-房源探索" / "night.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(task, _night_ads(data), clock=clock, geography=data)

    @property
    def handlers(self) -> Handlers:
        return dict.fromkeys(self._operations, self.handle)

    def handle(self, call: ToolCall) -> ToolResponse:
        call.check_task(self.task)
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("时钟必须带时区")
        try:
            data, ids, empty = self._operations[call.name](call.args, now)
        except QueryError as exc:
            return ToolResponse(call_id=call.call_id, status="ERROR", data=None, evidence_refs=[],
                                error=dict(code=exc.code, retryable=False, message=str(exc)))
        ref = "E-" + uuid4().hex
        response = ToolResponse(call_id=call.call_id, status="EMPTY" if empty else "OK",
                                data=data, evidence_refs=[ref], error=None)
        self.evidence[ref] = dict(call=call.model_dump(mode="json"), observed_at=now.isoformat(),
                                  source_versions=self.versions.copy(),
                                  result=response.model_dump(mode="json"),
                                  rows=[self._origin(self.ads[key]) for key in ids])
        return response

    @staticmethod
    def _origin(ad: Advertisement) -> dict:
        row = ad.listing
        return dict(listing_id=row.listing_id, source_id=row.source_id,
                    source_version=row.source_version, source_row=row.source_row,
                    observed_at=row.observed_at.isoformat(), expires_at=ad.expires.isoformat())

    def _area_check(self, args: dict) -> None:
        if not set(args["area_ids"]) <= self.areas:
            raise QueryError("OUT_OF_SCOPE", "区域超出授权范围")

    def _search(self, args: dict, now: datetime) -> tuple:
        self._area_check(args)
        sources, areas = set(args["source_ids"]), set(args["area_ids"])
        if not sources <= self.sources:
            raise QueryError("OUT_OF_SCOPE", "渠道超出授权范围")
        if any((area, source) not in self.coverage for area in areas for source in sources):
            raise QueryError("SOURCE_UNAVAILABLE", "本快照未覆盖所请求的渠道或区域")
        stops = args.get("stop_ids", [])
        if stops and not set(stops) <= self.stations:
            raise QueryError("SOURCE_UNAVAILABLE", "缺少站点距离")
        query = args.get("query", "").strip().casefold()
        signature = json.dumps({k: v for k, v in args.items() if k != "cursor"}, sort_keys=True)
        offset, scope = 0, "Q-" + uuid4().hex
        if "cursor" in args:
            page = self._pages.get(args["cursor"])
            if not page or page[0] != signature:
                raise QueryError("INVALID_CURSOR", "游标不属于当前查询")
            _, offset, scope = page
        matches = []
        for key, ad in sorted(self.ads.items()):
            row = ad.listing
            if ad.area not in areas or row.source_id not in sources:
                continue
            if row.observed_at > now:
                raise QueryError("STALE_SOURCE", "快照尚未生效")
            if stops and not any(ad.distances_m.get(s, float("inf")) <= args["radius_m"]
                                 for s in stops):
                continue
            if query and query not in (row.name or "").casefold() and query not in key.casefold():
                continue
            if (row.state == "UNAVAILABLE" or not _matches(row, self.hard)
                    or not _matches(row, args["filters"])):
                continue
            matches.append(key)
        end = offset + int(args["limit"])
        keys = matches[offset:end]
        cursor = None
        if end < len(matches):
            cursor = uuid4().hex
            self._pages[cursor] = (signature, end, scope)
        items = [self.ads[k].listing.model_dump(mode="json", include={
            "listing_id", "place_id", "source_id", "source_version", "rent_fen", "missing_fields"
        }) for k in keys]
        for item in items:
            if now >= self.ads[item["listing_id"]].expires:
                item["missing_fields"].append("availability")
            if "lease_months" in self.hard:
                item["missing_fields"].append("lease_months")
        return dict(items=items, scope_id=scope, next_cursor=cursor), keys, not keys

    def _get(self, key: str) -> Advertisement:
        if key not in self.ads:
            raise QueryError("OUT_OF_SCOPE", "挂牌不存在或未授权")
        return self.ads[key]

    def _detail(self, args: dict, now: datetime) -> tuple:
        ad = self._get(args["listing_id"])
        row = ad.listing
        data = listing_detail(row, args, now)
        if now >= ad.expires:
            data["missing_fields"].append("availability")
        return data, [row.listing_id], False

    def _groups(self, args: dict, now: datetime) -> tuple:
        units = {}
        for key in args["listing_ids"]:
            ad = self._get(key)
            if ad.listing.observed_at > now:
                raise QueryError("STALE_SOURCE", "快照尚未生效")
            units.setdefault(ad.unit, []).append(key)
        groups = []
        for members in units.values():
            members.sort()
            groups.append(dict(canonical_id=members[0], member_ids=members,
                               match="EXACT" if len(members) > 1 else "DISTINCT",
                               basis="已核实的房屋单元编号"))
        return dict(groups=groups), args["listing_ids"], False

    def _availability(self, args: dict, now: datetime) -> tuple:
        move = date.fromisoformat(args["move_in"])
        hard = self.hard.get("move_in")
        if hard and move != date.fromisoformat(hard):
            raise QueryError("OUT_OF_SCOPE", "入住日与任务不一致")
        items = []
        for key in args["listing_ids"]:
            ad = self._get(key)
            row = ad.listing
            state = row.state
            if row.observed_at > now:
                raise QueryError("STALE_SOURCE", "快照尚未生效")
            if now >= ad.expires:
                state = "UNKNOWN"
            elif state == "AVAILABLE":
                if row.available_from is None:
                    state = "UNKNOWN"
                elif row.available_from > move:
                    state = "UNAVAILABLE"
            items.append(dict(listing_id=key, state=state, observed_at=row.observed_at.isoformat(),
                              expires_at=ad.expires.isoformat(),
                              available_from=row.available_from.isoformat() if row.available_from else None))
        return dict(items=items), args["listing_ids"], False

    def _geo_time(self, args: dict) -> datetime:
        if not self.geo:
            raise QueryError("SOURCE_UNAVAILABLE", "当前快照没有地图或班次数据")
        if self.geo["area_id"] not in self.areas:
            raise QueryError("OUT_OF_SCOPE", "地点超出授权区域")
        at = _instant(args["at"])
        if not _instant(self.geo["observed_at"]) <= at < _instant(self.geo["expires_at"]):
            raise QueryError("SOURCE_UNAVAILABLE", "查询时刻不在模拟数据覆盖范围")
        return at

    def _places(self, args: dict, now: datetime) -> tuple:
        self._geo_time(args)
        places = [dict(p, crs="WGS84", precision="ENTRANCE", entrances=[p["place_id"]],
                       source_version=self.geo["version"]) for p in self.geo["places"]
                  if args["city"] == p["city"] and args["text"] in p["name"]]
        return dict(places=places), [], not places

    def _stops(self, args: dict, now: datetime) -> tuple:
        self._area_check(args)
        at = self._geo_time(args)
        stops = []
        for service in self.geo["services"]:
            start = _instant(service["from"])
            if (service["line_id"] == args["line_id"] and service["direction"] == args["direction"]
                    and start <= at < _instant(service["until"])
                    and self.geo["area_id"] in args["area_ids"]):
                stops.extend(dict(s, area_id=self.geo["area_id"], service_date=start.date().isoformat(),
                                  timetable_ref=service["timetable_ref"]) for s in service["stops"])
        return dict(stops=stops), [], not stops
