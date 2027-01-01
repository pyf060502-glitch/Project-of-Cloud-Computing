"""Analyst 离线通勤与配套核验。路段、查询引用和票价仅在本次任务内有效。"""

import json
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta
from heapq import heappop, heappush
from math import ceil
from typing import Callable, Optional
from uuid import uuid4

from rental.adapters.demo import DESTINATION_ALIASES, DOCS, DemoSnapshot
from rental.agents import Handlers
from rental.schemas import Commute, Message, ToolCall, ToolResponse


def load_network() -> dict:
    path = DOCS / "11-定位出行与周边核验" / "transit.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _ref(prefix: str) -> str:
    return prefix + "-" + uuid4().hex


def _minutes(start: datetime, end: datetime) -> int:
    return ceil((end - start).total_seconds() / 60)


def selected_route(trip: dict) -> dict:
    """仅偏好设施无法停留时，不能把失败的绕行方案拿去计费。"""
    routes = trip["routes"]
    if trip["state"] == "USABLE" and any(s["state"] != "OPEN" for s in trip["stops"]):
        return routes["direct"]
    return routes.get("via", routes["direct"])


def breakdown(route: dict) -> dict:
    """换乘步行归入步行，换乘等待归入候车。"""
    legs = route["legs"]
    rides = [leg for leg in legs if leg["mode"] != "WALK"]
    parts = dict(walk=sum(l["duration_min"] for l in legs if l["mode"] == "WALK"),
                 ride=sum(l["duration_min"] for l in rides),
                 wait=sum(l["wait_min"] for l in legs),
                 stay=sum(s["stay_min"] for s in route["stops"]))
    total = _minutes(_time(route["depart_at"]), _time(route["arrive_at"]))
    if total != route["duration_min"] or not legs or any(v < 0 for v in parts.values()):
        raise ValueError("路线分段与总时长不一致")
    # 秒级班次以首尾时差为准，逐段等待向上取整。
    return dict(**parts, total=total, transfers=max(0, len(rides) - 1))


class TripError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class TransitTools:
    """绑定一次已授权的调查。汇总票价和独立分段路网使用不同数据版本。"""

    def __init__(self, task: Message, snapshot: DemoSnapshot, *, network: Optional[dict] = None,
                 clock: Optional[Callable[[], datetime]] = None):
        if (task.type != "TASK" or task.recipient != "Analyst"
                or "TRIP" not in task.payload["input"]["checks"]):
            raise ValueError("需要含 TRIP 的 Analyst 任务")
        self.task = task.model_copy(deep=True)
        self.snapshot = snapshot
        self.network = load_network() if network is None else deepcopy(network)
        self.version = self.network["version"]
        self.zone = _time(self.network["observed_at"]).tzinfo
        self.day = self.network["service_date"]
        self.clock = clock or (lambda: _time(self.task.at))
        self._cache = {}
        self._checked = {}
        self.ids = set(task.payload["input"]["listing_ids"])
        self.constraints = self.task.payload["constraints"]
        self.routine = self.constraints.get("routine", {})
        self.work = self.network["work"]
        self.homes = {v: k for k, v in self.network["homes"].items() if k in self.ids}
        self.places = set(self.homes) | ({self.work} if self.homes else set())
        if "places" in self.constraints:
            self.places.intersection_update(self.constraints["places"])
        self.pois = {p["entrance_id"]: p for p in self.network["pois"]}
        self.edges = defaultdict(list)
        for start, end, duration, meters in self.network["walks"]:
            self.edges[start].append(dict(mode="WALK", to=end, min=duration, m=meters, fen=0))
        for service in self.network["services"]:
            self.edges[service["from"]].append(service)
        self.fares: dict[str, Commute] = {}
        self.evidence = {}
        self._routes = {}
        self._paths = {}
        self._operations = dict(lookup_commute=self._lookup, resolve_place=self._resolve,
                                route=self._route, search_poi=self._poi, check_trip=self._check)

    @property
    def handlers(self) -> Handlers:
        return dict.fromkeys(self._operations, self.handle)

    def resume_routes(self, previous: "TransitTools") -> list[dict]:
        """只恢复宿主再次授权的原始路线，不接受模型提交的分段或票价。"""
        self.ensure_current()
        if (self.task.session_id != previous.task.session_id
                or self.snapshot.source_version != previous.snapshot.source_version
                or self.task.constraint_version != previous.task.constraint_version
                or self.constraints != previous.constraints or self.network != previous.network):
            raise ValueError("不能跨会话、约束或路网复用分段")
        restored = []
        for ref in self.task.payload["evidence_refs"]:
            if ref not in previous._routes:
                continue
            route = deepcopy(previous._routes[ref])
            if not {route["origin"], route["destination"]} <= self.places:
                raise ValueError("续派路线超出授权范围")
            self._routes[ref] = route
            self._paths[tuple(route["leg_refs"])] = route
            self.fares[ref] = previous.fares[ref]
            restored.append(dict(route_ref=ref, listing_id=self.fares[ref].listing_id,
                                 leg_refs=list(route["leg_refs"]), stops=deepcopy(route["stops"])))
        return restored

    def ensure_current(self):
        """固定教学快照按服务日验算。动态快照可另外声明带时区的 expires_at。"""
        if "expires_at" in self.network:
            try:
                expires = _time(self.network["expires_at"])
            except (AttributeError, TypeError, ValueError) as exc:
                raise TripError("STALE_SOURCE", "无法核实快照有效期") from exc
            now = self.clock()
            observed = _time(self.network["observed_at"])
            if (expires.utcoffset() is None or now.utcoffset() is None
                    or observed.utcoffset() is None or not observed <= now < expires):
                raise TripError("STALE_SOURCE", "路网或设施快照不在有效期内")

    def round_trip(self, outbound_ref: str, returning: "TransitTools", inbound_ref: str) -> dict:
        """配对同一需求版本下分别授权的两程 check_trip 记录。"""
        self.ensure_current()
        returning.ensure_current()
        if (self.task.session_id != returning.task.session_id
                or self.task.constraint_version != returning.task.constraint_version
                or self.constraints.get("work") != returning.constraints.get("work")
                or self.network != returning.network
                or self.snapshot.source_version != returning.snapshot.source_version):
            raise ValueError("往返必须属于同一会话、需求版本与数据快照")
        out, back = self._checked.get(outbound_ref), returning._checked.get(inbound_ref)
        if not out or not back:
            return dict(state="UNKNOWN", missing_fields=[k for k, v in
                        (("outbound", out), ("inbound", back)) if not v])
        a, b = (selected_route(t) for t in (out, back))
        if (out["listing_id"] != back["listing_id"] or a["destination"] != self.work
                or b["origin"] != self.work or a["origin"] != b["destination"]
                or _time(a["arrive_at"]) > _time(b["depart_at"])):
            raise ValueError("往返方向、地点或时序不一致")
        states = {out["state"], back["state"]}
        state = next(k for k in ("UNUSABLE", "UNKNOWN", "CONDITIONAL", "USABLE") if k in states)
        result = dict(state=state, listing_id=out["listing_id"], outbound=breakdown(a),
                      inbound=breakdown(b), trip_refs=[outbound_ref, inbound_ref],
                      missing_fields=sorted(set(out["missing_fields"] + back["missing_fields"])))
        if state == "USABLE":
            result.update(outbound_ref=a["route_ref"], inbound_ref=b["route_ref"],
                          fare_fen=a["fare_fen"] + b["fare_fen"])
        return result

    def handle(self, call: ToolCall) -> ToolResponse:
        call.check_task(self.task)
        if call.name not in self._operations:
            raise ValueError("不是通勤工具")
        try:
            if call.name != "lookup_commute":
                self.ensure_current()
            # 缓存仅限这个授权任务。复用分段和核验编号，每次调用仍记录独立回执。
            key = (call.name, json.dumps(call.args, sort_keys=True))
            if key not in self._cache:
                self._cache[key] = self._operations[call.name](call.args)
            data, status = deepcopy(self._cache[key])
        except TripError as exc:
            return ToolResponse(call_id=call.call_id, status="ERROR", data=None, evidence_refs=[],
                                error=dict(code=exc.code, retryable=False, message=str(exc)))
        ref = _ref("E")
        refs = [ref]
        if call.name == "lookup_commute":
            refs.append(data["record_id"])
        if call.name == "route":
            refs.extend(r["route_ref"] for r in data["routes"])
        if "trip_ref" in data:
            refs.append(data["trip_ref"])
        error = (dict(code="MISSING_DATA", retryable=False, message="存在未核实资料")
                 if status == "PARTIAL" else None)
        response = ToolResponse(call_id=call.call_id, status=status, data=data,
                                evidence_refs=refs, error=error)
        record = dict(call=call.model_dump(mode="json"), result=response.model_dump(mode="json"),
                      version=data.get("source_version", self.version))
        for key in refs:
            if key not in self.evidence:
                self.evidence[key] = record
        if "trip_ref" in data:
            self._checked[data["trip_ref"]] = deepcopy(data)
        return response

    def _lookup(self, args: dict) -> tuple:
        if args["listing_id"] not in self.ids:
            raise TripError("OUT_OF_SCOPE", "未授权的房源")
        if self.routine:
            raise TripError("MISSING_DATA", "指定出发时刻须核对分段路线，不能套用汇总值")
        names = DESTINATION_ALIASES
        dest = names.get(args["destination"], args["destination"])
        allowed = self.constraints.get("work", {}).get("destination")
        if allowed and names.get(allowed, allowed) != dest:
            raise TripError("OUT_OF_SCOPE", "通勤终点不匹配")
        row = self.snapshot.commutes.get((args["listing_id"], dest, args["period"]))
        if not row:
            raise TripError("MISSING_DATA", "该时段没有汇总数据，请查分段路线")
        if (row.source_version != self.snapshot.source_version or row.listing_id != args["listing_id"]
                or row.destination != dest or row.period != args["period"]):
            raise TripError("STALE_SOURCE", "通勤汇总快照过期")
        self.fares[row.record_id] = row
        return row.model_dump(mode="json"), "PARTIAL" if row.missing_fields else "OK"

    def _local(self, text: str) -> datetime:
        return _time(text).astimezone(self.zone)

    def _stamp(self, value: str) -> datetime:
        if "T" in value:
            return self._local(value)
        return datetime.fromisoformat(self.day + "T" + value).replace(tzinfo=self.zone)

    def _resolve(self, args: dict) -> tuple:
        at = self._local(args["at"])
        places = [dict(p, precision="ENTRANCE", crs="WGS84", entrances=[p["place_id"]],
                       access=self._access(p["place_id"], at),
                       observed_at=self.network["observed_at"], source_version=self.version)
                  for p in self.network["places"] if p["place_id"] in self.places
                  and args["city"] == p["city"] and args["text"] in p["name"]]
        return {"places": places}, "OK" if places else "EMPTY"

    def _access(self, entrance: str, at: datetime) -> str:
        hours = self.network["entrance_hours"].get(entrance)
        return self._hours({"hours": hours}, at, at)

    def _hours(self, poi: dict, arrival: datetime, leave: datetime) -> str:
        if poi["hours"] is None:
            return "UNKNOWN"
        covered = arrival.date().isoformat() == self.day
        windows = []
        for opening, closing in poi["hours"]:
            start, end = self._stamp(opening), self._stamp(closing)
            if end < start:
                end += timedelta(days=1)
            windows.append((start, end))
        # 相接或重叠的区间可连续停留，真正的空档不能跨越。
        until = arrival
        for start, end in sorted(windows):
            if start > until:
                break
            until = max(until, end)
        if until > arrival:
            return "OPEN" if leave <= until else "CLOSES_EARLY"
        return "CLOSED" if covered else "UNKNOWN"

    def _walks(self, origin: str) -> dict:
        """按步行时间、距离依次比较，禁止用发现半径代替路程。"""
        queue = [(0, 0, origin)]
        best = {}
        while queue:
            minutes, meters, node = heappop(queue)
            if node in best:
                continue
            best[node] = (minutes, meters)
            for edge in self.edges[node]:
                if edge["mode"] == "WALK" and edge["to"] not in best:
                    heappush(queue, (minutes + edge["min"], meters + edge["m"], edge["to"]))
        return best

    def _poi(self, args: dict) -> tuple:
        area = args["area_or_path"]
        if "route_ref" in area:
            route = self._routes.get(area["route_ref"])
            if not route:
                raise TripError("OUT_OF_SCOPE", "无效路线引用")
            listing_id = self.fares[area["route_ref"]].listing_id
            nodes = {route["origin"]} | {leg["to"] for leg in route["legs"]}
        else:
            if area["place_id"] not in self.places:
                raise TripError("OUT_OF_SCOPE", "地点未授权")
            listing_id = self.homes.get(area["place_id"])
            nodes = {area["place_id"]}
        at = self._local(args["at"])
        walks = self._walks(area["place_id"]) if "place_id" in area else {}
        stay = max((need["stay_min"] for need in self.constraints.get("amenities", [])
                    if need["category"] == args["category"]), default=0)
        items = []
        for poi in self.pois.values():
            if poi["category"] != args["category"]:
                continue
            distances = [d for k, d in poi["near_m"].items() if k in nodes]
            if distances and min(distances) <= area["radius_m"]:
                item = {k: v for k, v in poi.items() if k != "near_m"}
                minutes, meters = walks.get(poi["entrance_id"], (None, None))
                items.append(dict(item, distance_m=min(distances), walk_min=minutes, walk_m=meters,
                                  at_state=self._hours(poi, at, at), stay_min=stay,
                                  stay_state=self._hours(poi, at, at + timedelta(minutes=stay)),
                                  service_date=self.day, source_version=self.version,
                                  updated_at=self.network["observed_at"]))
        items.sort(key=lambda p: (p["walk_min"] is None, p["walk_min"], p["distance_m"], p["poi_id"]))
        data = {"pois": items}
        if listing_id:
            data["listing_id"] = listing_id
        return data, "OK" if items else "EMPTY"

    def _paths_to(self, node, end, modes, via, visited=()):
        """只枚举小型教学路网中的简单路径，先确认连通性再逐班验算。"""
        if node == end:
            if not via:
                yield []
            return
        for edge in self.edges[node]:
            target = edge["to"]
            if target in visited or edge["mode"] not in modes:
                continue
            rest = via
            if target in self.pois:
                if not via or target != via[0]:
                    continue
                rest = via[1:]
            for tail in self._paths_to(target, end, modes, rest, visited + (node,)):
                yield [edge] + tail

    def _simulate(self, path, args, start):
        now, node = start, args["origin"]
        access = self._access(node, start)
        if access != "OPEN":
            return None, dict(reason="ENTRANCE_" + access, entrance=node, at=start.isoformat())
        stays = {v["entrance_id"]: v["stay_min"] for v in args["via"]}
        legs, stops = [], []
        for edge in path:
            depart = now
            if edge["mode"] != "WALK":
                times = [] if edge.get("suspended") else sorted(
                    self._stamp(t) for t in edge.get("departures", []))
                if not times:
                    return None, dict(reason="NO_SERVICE" if edge.get("suspended") else "MISSING_TIMETABLE",
                                      station=node, line=edge["id"])
                depart = next((t for t in times if t >= now), None)
                if depart is None:
                    return None, dict(reason="MISSED_LAST", station=node, line=edge["id"],
                                      reached_at=now.isoformat(), last_at=times[-1].isoformat())
            arrival = depart + timedelta(minutes=edge["min"])
            leg = dict(leg_ref=_ref("LEG"), origin=node, to=edge["to"], mode=edge["mode"],
                       depart_at=depart.isoformat(), arrive_at=arrival.isoformat(),
                       wait_min=_minutes(now, depart), duration_min=edge["min"],
                       distance_m=edge["m"], fare_fen=edge["fen"], timetable_ref=edge.get("id"))
            legs.append(leg)
            now, node = arrival, edge["to"]
            if node in stays:
                poi = self.pois[node]
                now += timedelta(minutes=stays[node])
                stops.append(dict(poi_id=poi["poi_id"], arrival_leg_ref=leg["leg_ref"],
                                  stay_min=stays[node], category=poi["category"],
                                  arrive_at=arrival.isoformat(), leave_at=now.isoformat(),
                                  state=self._hours(poi, arrival, now)))
        access = self._access(node, now)
        if access != "OPEN":
            return None, dict(reason="ENTRANCE_" + access, entrance=node, at=now.isoformat())
        route = dict(route_ref=_ref("R"), origin=args["origin"], destination=node,
                     depart_at=start.isoformat(), arrive_at=now.isoformat(), legs=legs, stops=stops,
                     leg_refs=[leg["leg_ref"] for leg in legs], duration_min=_minutes(start, now),
                     distance_m=sum(leg["distance_m"] for leg in legs),
                     fare_fen=sum(leg["fare_fen"] for leg in legs), source_version=self.version)
        return route, None

    def _route(self, args: dict) -> tuple:
        origin, dest = args["origin"], args["destination"]
        modes = set(args["modes"])
        if (not {origin, dest} <= self.places or origin == dest or self.work not in (origin, dest)
                or not modes <= set(self.routine.get("modes", ["WALK", "BUS", "RAIL"]))):
            raise TripError("OUT_OF_SCOPE", "出行地点或方式未授权")
        start = self._local(args["depart_at"])
        if self.routine and start != self._local(self.routine["depart_at"]):
            raise TripError("OUT_OF_SCOPE", "出发时间与本次作息不符")
        if start.date().isoformat() != self.day:
            raise TripError("MISSING_DATA", "缺少该服务日数据")
        via = [v["entrance_id"] for v in args["via"]]
        routes, failures = [], []
        for path in self._paths_to(origin, dest, modes, via):
            route, failure = self._simulate(path, args, start)
            if failure:
                failures.append(failure)
                continue
            routes.append(route)
            self._routes[route["route_ref"]] = route
            self._paths[tuple(route["leg_refs"])] = route
            outbound = dest == self.work
            self.fares[route["route_ref"]] = Commute(
                listing_id=self.homes[origin if outbound else dest], source_id="LIFE",
                source_version=self.version, observed_at=_time(self.network["observed_at"]),
                record_id=route["route_ref"], destination=self.work, period=start.isoformat(),
                direction="OUTBOUND" if outbound else "INBOUND", symmetric=False,
                commute_min=route["duration_min"], fare_fen=route["fare_fen"])
        if not routes and not failures:
            raise TripError("MISSING_PATH", "没有可核实的连通路径")
        routes.sort(key=lambda r: (r["duration_min"], r["fare_fen"]))
        partial = any(f["reason"] in ("MISSING_TIMETABLE", "ENTRANCE_UNKNOWN") for f in failures)
        home = dest if origin == self.work else origin
        return dict(listing_id=self.homes[home], routes=routes, failures=failures), "PARTIAL" if partial else "OK"

    def _check(self, args: dict) -> tuple:
        routes = {k: self._paths.get(tuple(refs)) for k, refs in args["legs"].items()}
        direct, via = routes["direct"], routes.get("via")
        if not all(routes.values()) or direct["stops"] or (via and not via["stops"]):
            raise TripError("INVALID_ROUTE", "须引用已登记的完整直接或经停路线")
        if via and any(direct[k] != via[k] for k in ("origin", "destination", "depart_at")):
            raise TripError("INVALID_ROUTE", "对比路线的起终点或出发时刻不一致")
        selected = via or direct
        stops = selected["stops"]
        if args["stops"] != [{k: s[k] for k in ("poi_id", "arrival_leg_ref", "stay_min")} for s in stops]:
            raise TripError("INVALID_ROUTE", "经停或停留时间变化须重新查路线")
        limit, scope = args["limits"]["max_min"], args["limits"]["scope"]
        work = self.constraints.get("work", {})
        expected = self.routine.get("limit_scope", scope)
        if expected == "UNDECIDED":
            expected = "BOTH"
        if scope != expected or limit != work.get("commute_limit_min", limit):
            raise TripError("OUT_OF_SCOPE", "不能改写用户的时间限制")
        conflicts, unknown = [], []
        needs = self.constraints.get("amenities", [])
        optional = {n["category"] for n in needs if not n["required"]} - {
            n["category"] for n in needs if n["required"]}
        for stop in stops:
            if stop["category"] in optional and scope == "DIRECT" and all(
                    s["category"] in optional for s in stops):
                continue
            if stop["state"] == "UNKNOWN":
                unknown.append(stop["poi_id"])
            elif stop["state"] != "OPEN":
                conflicts.append(stop["poi_id"])
        amenities = []
        for need in needs:
            matches = [s for s in stops if s["category"] == need["category"]
                       and s["stay_min"] >= need["stay_min"]]
            state = ("USABLE" if any(s["state"] == "OPEN" for s in matches)
                     else "UNKNOWN" if not matches or any(s["state"] == "UNKNOWN" for s in matches)
                     else "UNUSABLE")
            amenities.append(dict(need, state=state))
            if need["required"] and state == "UNKNOWN":
                unknown.append(need["category"])
        direct_min = direct["duration_min"]
        via_min = via["duration_min"] if via else None
        direct_ok = limit is None or direct_min <= limit
        via_ok = None if not via else limit is None or via_min <= limit
        if scope in ("BOTH", "WITH_STOP") and not via:
            unknown.append("via")
        if scope == "DIRECT" and not direct_ok:
            conflicts.append("direct_min")
        if scope == "WITH_STOP" and via_ok is False:
            conflicts.append("via_min")
        if scope == "BOTH" and not direct_ok and via_ok is False:
            conflicts.append("both_limits")
        clarify = bool(scope == "BOTH" and via and direct_ok != via_ok and not conflicts and not unknown)
        state = ("UNUSABLE" if conflicts else "UNKNOWN" if unknown
                 else "CONDITIONAL" if clarify else "USABLE")
        home = direct["destination"] if direct["origin"] == self.work else direct["origin"]
        return dict(trip_ref=_ref("TRIP"), listing_id=self.homes[home], destination=self.work,
                    source_version=self.version, commute_min=direct_min, distance_m=direct["distance_m"],
                    via_min=via_min, detour_min=via_min - direct_min if via else None,
                    via_distance_m=via["distance_m"] if via else None,
                    direct_fare_fen=direct["fare_fen"], via_fare_fen=via["fare_fen"] if via else None,
                    direct_arrive_at=direct["arrive_at"], via_arrive_at=via["arrive_at"] if via else None,
                    direct_within_limit=direct_ok, via_within_limit=via_ok,
                    needs_clarification=clarify, routes=routes, stops=stops,
                    amenities=amenities, conflicts=conflicts, missing_fields=unknown,
                    state=state), "PARTIAL" if unknown else "OK"
