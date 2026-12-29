"""开发者 A 的离线联合验收。固定测试步骤，不实现 Coordinator、持久化或预约。"""

import json
import unittest
from dataclasses import replace
from datetime import timedelta

from mock_model_client import MockModelClient
from test_auditor import batch, investigate, read
from test_ranking import BASE, NOW
from test_scout import verify
from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.agents.analyst import AnalystAgent
from rental.agents.auditor import AuditorAgent
from rental.agents.scout import ScoutAgent
from rental.ranking import rank_candidates
from rental.schemas import Constraints, Message, RankingCandidate, RankingClaim
from rental.tools.analyst import AnalystTools
from rental.tools.clauses import ClauseTools
from rental.tools.listings import ScoutTools, demo_ads


def located(snapshot):
    """H 系列没有地点编号。只补测试地点标识，不赋予坐标或分段路线能力。"""
    rows = {}
    for key, row in snapshot.listings.items():
        gaps = tuple(f for f in row.missing_fields if f != "place_id")
        rows[key] = row.model_copy(update={"place_id": "SIM-" + key, "missing_fields": gaps})
    return replace(snapshot, listings=rows)


def finish(output, suggestion=None):
    return json.dumps(dict(action="finish", result=dict(status="COMPLETE", summary="提交本次核验记录",
                           evidence_refs=[], output=output, request=suggestion)))


def nominate(request):
    page = request.observations[0]
    candidates = [dict(listing_id=item["listing_id"], place_id=item["place_id"] or "unknown",
                       source_ids=[item["source_id"]], missing_fields=item["missing_fields"],
                       evidence_refs=page["evidence_refs"]) for item in page["data"]["items"]]
    return finish(dict(candidates=candidates, excluded=[], searched_scopes=[page["data"]["scope_id"]],
                       exhausted=page["data"]["next_cursor"] is None))


def price(request):
    fares = {fare["listing_id"]: ref for ref, fare in request.context["fares"].items()}
    fares.update({o["data"]["listing_id"]: o["data"]["record_id"] for o in request.observations})
    calls = []
    for key in request.task["input"]["listing_ids"]:
        group = dict(days=request.context["days_per_month"], outbound_ref=fares[key], inbound_ref=fares[key])
        calls.append(("calculate_cost", dict(listing_id=key, travel_days=[group],
                                             fee_refs=request.context["fee_refs_by_listing"].get(key, []))))
    return batch(*calls)


def submit_costs(request):
    rows = []
    for obs in request.observations:
        if obs["name"] == "calculate_cost":
            bill = obs["data"]
            rows.append(dict(listing_id=bill["listing_id"], monthly_fen=bill["monthly_fen"],
                             upfront_fen=bill["upfront_fen"], basis=bill["basis"], cost_ref=bill["cost_ref"],
                             trip_ref=bill["fare_refs"][0], commute_min=None, via_min=None, distance_m=None,
                             missing_fields=bill["missing_fields"], evidence_refs=obs["evidence_refs"]))
    return finish({"assessments": rows})


def challenge(request):
    reviews = [o["data"]["review"] for o in request.observations if o["name"] == "check_rules"]
    owners = request.context["claim_listings"]
    for row in reviews:
        claim = next((ref for ref, key in owners.items() if key == row["listing_id"]), None)
        if claim and row["verdict"] == "CLEAR" and row["fees"]:
            return finish({"reviews": reviews}, dict(action="REVISE", role="Analyst",
                          listing_id=row["listing_id"], target_claim_id=claim, reason="核对新增必付项"))
    return finish({"reviews": reviews})


class FixtureHost:
    """只为本组测试保留任务信封、证据、历史账单与当前排序输入。"""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.messages, self.calls = [], []
        self.rows, self.fares, self.reviews, self.bills = {}, {}, {}, {}
        self.deadline = NOW + timedelta(minutes=4)

    def task(self, role, goal, inputs, refs=()):
        seq = len(self.messages) + 1
        constraints = {"Scout": ("home", "budget"), "Analyst": ("work", "budget"),
                       "Auditor": ("home",)}[role]
        return Message(protocol_version="1.0", session_id="acceptance", task_id=f"T{seq}", seq=seq,
                       message_id=f"M{seq}", constraint_version=1, type="TASK", at=NOW.isoformat(),
                       sender="Host", recipient=role, reply_to=None, payload=dict(
                           goal=goal, constraints={k: BASE[k] for k in constraints},
                           evidence_refs=list(dict.fromkeys(refs)), input=inputs,
                           budget_left=dict(dispatches=20-len(self.messages)//2, tool_calls=60-len(self.calls),
                                            deadline=self.deadline.isoformat())))

    def dispatch(self, msg, agent_type, tools, context, *steps):
        def trace(handler):
            def invoke(call):
                self.calls.append(call)
                return handler(call)
            return invoke

        agent = agent_type(MockModelClient(*steps), clock=lambda: NOW)
        result = run_checked(agent, msg, context, {k: trace(v) for k, v in tools.handlers.items()})
        reply = Message(**{**msg.model_dump(), "type": "RESULT", "sender": msg.recipient, "recipient": "Host",
                           "seq": msg.seq + 1, "message_id": f"M{msg.seq+1}", "reply_to": msg.message_id,
                           "payload": result.model_dump(mode="json")})
        self.messages.extend([msg, reply])
        return reply.check_reply(msg)

    def scout(self, limit):
        scope = dict(area_ids=["Z1"], source_ids=["DEMO"], exclude_ids=list(self.rows), limit=limit)
        msg = self.task("Scout", "按原条件补搜" if self.rows else "找首批候选", scope)
        tools = ScoutTools(msg, demo_ads(self.snapshot), clock=lambda: NOW)
        query = dict(area_ids=scope["area_ids"], source_ids=scope["source_ids"], filters={}, limit=limit)
        result = self.dispatch(msg, ScoutAgent, tools, {}, batch(("search_listings", query)), verify, nominate)
        for item in result.output["candidates"]:
            key = item["listing_id"]
            sources = [tools.evidence[ref] for ref in item["evidence_refs"]]
            if not any(s["call"]["name"] == "get_listing" and s["call"]["args"]["listing_id"] == key
                       for s in sources):
                raise AssertionError("候选未关联本房的详情证据")
            self.rows[key] = RankingCandidate(session_id=msg.session_id, constraint_version=msg.constraint_version,
                listing=self.snapshot.listings[key], expires_at=self.deadline,
                spec_eval=RankingClaim(state="VERIFIED", evidence_refs=item["evidence_refs"]))
        return result

    def audit(self, ids):
        owners = {"CL-" + self.rows[k].bill["cost_ref"]: k for k in ids if self.rows[k].bill}
        refs = [ref for k in ids for ref in self.rows[k].spec_eval.evidence_refs]
        refs.extend(self.rows[k].bill["cost_ref"] for k in owners.values())
        msg = self.task("Auditor", "核实租约和强制收费", dict(listing_ids=ids, document_refs=[],
                        reply_refs=[], claim_refs=list(owners)), refs)
        tools = ClauseTools(msg, self.snapshot, clock=lambda: NOW)
        result = self.dispatch(msg, AuditorAgent, tools, dict(tools.context, claim_listings=owners),
                               read, investigate, challenge)
        for review in result.output["reviews"]:
            key = review["listing_id"]
            state = {"CLEAR": "VERIFIED", "BLOCK": "REJECTED", "UNKNOWN": "PENDING"}[review["verdict"]]
            risk = RankingClaim(state=state, evidence_refs=review["evidence_refs"])
            self.rows[key] = self.rows[key].model_copy(update=dict(review=review, risk_eval=risk))
            if state == "VERIFIED":
                self.reviews[key] = tools.fee_review_for(result, key, expires_at=self.deadline)
        return result

    def analyze(self, ids, *, cost_only=False):
        reviews = [self.reviews[k] for k in ids if k in self.reviews]
        fares = {self.fares[k].record_id: self.fares[k] for k in ids} if cost_only else {}
        refs = list(fares) + [ref for r in reviews for ref in r.evidence_refs]
        refs.extend(ref for k in ids for ref in self.rows[k].spec_eval.evidence_refs)
        inputs = dict(listing_ids=ids, checks=["COST"] if cost_only else ["TRIP", "COST"],
                      fee_refs=[fee.fee_id for r in reviews for fee in r.fees])
        msg = self.task("Analyst", "仅重算费用" if cost_only else "核算通勤和费用", inputs, refs)
        tools = AnalystTools(msg, self.snapshot, clock=lambda: NOW, fares=fares, reviews=reviews)
        steps = [price, submit_costs]
        if not cost_only:
            steps.insert(0, batch(*[("lookup_commute", dict(listing_id=k, period="WEEKDAY-AM",
                                    destination=BASE["work"]["destination"])) for k in ids]))
        result = self.dispatch(msg, AnalystAgent, tools, tools.context, *steps)
        for item in result.output["assessments"]:
            key, ref = item["listing_id"], item["cost_ref"]
            bill = tools.cost.evidence[ref]["result"]["data"]
            if not cost_only:
                self.fares[key] = tools.transit.fares[item["trip_ref"]]
            if (bill["listing_id"] != key or item["trip_ref"] != self.fares[key].record_id
                    or any(bill[k] != item[k] for k in ("monthly_fen", "upfront_fen", "basis"))):
                raise AssertionError("账单或票价与角色结论不符")
            self.bills[ref] = bill
            state = "VERIFIED" if bill["basis"] == "REVIEWED" and not bill["missing_fields"] else "PENDING"
            claim = RankingClaim(state=state, evidence_refs=item["evidence_refs"])
            self.rows[key] = self.rows[key].model_copy(update=dict(
                bill=bill, cost_eval=claim, commutes=(self.fares[key],)))
        return result

    def rank(self):
        rows = [RankingCandidate.model_validate(row.model_dump()) for row in self.rows.values()]
        return rank_candidates(rows, Constraints(**BASE), session_id="acceptance", constraint_version=1, now=NOW)


def keys(items):
    return [row["listing_id"] for row in items]


class BusinessLoopTests(unittest.TestCase):
    def setUp(self):
        self.host = FixtureHost(located(load_snapshot()))

    def first_pass(self):
        host = self.host
        page = host.scout(5)
        ids = keys(page.output["candidates"])
        self.assertFalse(page.output["exhausted"])
        self.assertEqual(host.analyze(ids).status, "COMPLETE")
        self.assertFalse(host.rank()["items"])
        audit = host.audit(ids)
        self.assertEqual(audit.status, "COMPLETE")
        # 无附加费也要拿完整审核确认，不能直接把暂算标为已核验。
        unchanged = [key for key, review in host.reviews.items() if not review.fees]
        host.analyze(unchanged, cost_only=True)
        return audit.request

    def replenish(self, minimum=2):
        host = self.host
        current = host.rank()
        if len(current["items"]) >= minimum:
            return current
        before = set(host.rows)
        page = host.scout(5)
        ids = keys(page.output["candidates"])
        self.assertFalse(before.intersection(ids))
        self.assertEqual(set(host.messages[-2].payload["input"]["exclude_ids"]), before)
        if ids:
            # 补搜批次先取得合同，首次算账就使用完整费用。
            host.audit(ids)
            host.analyze([k for k in ids if k in host.reviews])
        return host.rank()

    def test_delayed_contract_reprice_rerank_and_replenish(self):
        host = self.host
        correction = self.first_pass()
        self.assertEqual((correction["action"], correction["role"]), ("REVISE", "Analyst"))
        key = correction["listing_id"]
        self.assertEqual(key, "H03")
        old = host.rows[key].bill
        self.assertEqual(correction["target_claim_id"], "CL-" + old["cost_ref"])
        self.assertEqual((old["monthly_fen"], old["upfront_fen"], old["basis"]),
                         (311200, 580000, "PROVISIONAL"))
        self.assertIn(key, keys(host.rank()["pending"]))
        self.assertEqual(host.rows["H02"].review["rule_ids"], ["R02", "R03"])
        start = len(host.calls)
        fare = host.fares[key]
        host.analyze([key], cost_only=True)
        change = host.calls[start:]
        self.assertEqual([(c.name, c.args["listing_id"]) for c in change], [("calculate_cost", key)])
        self.assertEqual(change[0].args["travel_days"][0]["inbound_ref"], fare.record_id)
        new = host.rows[key].bill
        self.assertEqual((new["monthly_fen"], new["upfront_fen"], new["basis"]), (346400, 615200, "REVIEWED"))
        self.assertCountEqual(new["applied_fee_ids"], [f.fee_id for f in host.reviews[key].fees])
        self.assertNotEqual(new["cost_ref"], old["cost_ref"])
        self.assertEqual(host.bills[old["cost_ref"]]["monthly_fen"], 311200)
        interim = host.rank()
        self.assertEqual(keys(interim["items"]), ["H05"])
        excluded = {r["listing_id"]: r for r in interim["excluded"]}
        self.assertIn("264.00", str(excluded[key]["reasons"]))
        self.assertNotIn(old["cost_ref"], excluded[key]["evidence_refs"])
        self.assertIn(new["cost_ref"], excluded[key]["evidence_refs"])
        self.assertIn("1400.00", str(excluded["H01"]["reasons"]))
        self.assertIn("3 分钟", str(excluded["H04"]["reasons"]))

        final = self.replenish()
        self.assertEqual([(r["listing_id"], r["score"]) for r in final["items"]],
                         [("H07", 75.48), ("H05", 48.28), ("H08", 31.48)])
        self.assertEqual(final["items"][1]["inspection_fields"], ["sunlight", "soundproofing"])
        self.assertEqual(set(keys(final["excluded"])), {"H01", "H02", "H03", "H04", "H06"})
        self.assertFalse(final["pending"])
        self.assertEqual([m.recipient for m in host.messages[::2]],
                         ["Scout", "Analyst", "Auditor", "Analyst", "Analyst", "Scout", "Auditor", "Analyst"])
        self.assertEqual([m.seq for m in host.messages], list(range(1, len(host.messages)+1)))
        self.assertLessEqual(len(host.calls), 60)
        self.assertEqual(sum(c.name == "lookup_commute" and c.args["listing_id"] == key for c in host.calls), 1)

    def test_remove_charges_no_unnecessary_replenishment(self):
        host = self.host
        leases = dict(host.snapshot.leases)
        lease = leases["H03"]
        leases["H03"] = lease.model_copy(update={"clauses": tuple(c for c in lease.clauses if c[0] != "7")})
        host.snapshot = replace(host.snapshot, leases=leases)
        self.assertIsNone(self.first_pass())
        count = len(host.calls)
        result = self.replenish()
        self.assertEqual(len(host.calls), count)
        self.assertEqual(set(keys(result["items"])), {"H03", "H05"})
        self.assertEqual(host.rows["H03"].bill["monthly_fen"], 311200)

    def test_unmodified_demo_does_not_invent_places(self):
        host = FixtureHost(load_snapshot())
        result = host.scout(8)
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(host.rows)
        self.assertEqual(len(result.output["excluded"]), 8)
        self.assertTrue(all("place_id" in row["reason"] for row in result.output["excluded"]))

    def test_contract_first_and_repeat_do_not_double_charge(self):
        host = self.host
        ids = keys(host.scout(5).output["candidates"])
        self.assertIsNone(host.audit(ids).request)
        host.analyze(list(host.reviews))
        first = host.rows["H03"].bill
        self.assertEqual(first["basis"], "REVIEWED")
        host.analyze(["H03"], cost_only=True)
        repeat = host.rows["H03"].bill
        self.assertEqual(first["monthly_fen"], 346400)
        self.assertEqual(first["items_fen"], repeat["items_fen"])
        self.assertEqual(first["upfront_items_fen"], repeat["upfront_items_fen"])
        self.assertEqual(len(set(repeat["applied_fee_ids"])), 2)
        self.assertEqual(keys(host.rank()["items"]), ["H05"])

    def test_permuted_snapshot_preserves_correction_and_ranking(self):
        source = load_snapshot()
        aliases = {key: f"UNIT-{n}" for key, n in zip(sorted(source.listings), (7, 3, 1, 4, 5, 2, 6, 8))}
        original = {v: k for k, v in aliases.items()}

        def rename(row):
            key = aliases[row.listing_id]
            update = {"listing_id": key}
            if hasattr(row, "lease_id"):
                update["lease_id"] = "LEASE-" + key
            if hasattr(row, "record_id"):
                update["record_id"] = f"{row.source_version}:{key}:{row.destination}:{row.period}"
            return row.model_copy(update=update)

        shuffled = replace(source,
            listings={aliases[k]: rename(v) for k, v in reversed(list(source.listings.items()))},
            leases={aliases[k]: rename(v) for k, v in source.leases.items()},
            reviews={aliases[k]: rename(v) for k, v in source.reviews.items()},
            commutes={(aliases[k], d, p): rename(v) for (k, d, p), v in source.commutes.items()},
            raw_rows={aliases[k]: dict(v, listing_id=aliases[k], lease_id="LEASE-" + aliases[k])
                      for k, v in source.raw_rows.items()})
        self.host = FixtureHost(located(shuffled))
        key = self.first_pass()["listing_id"]
        self.assertEqual(original[key], "H03")
        self.host.analyze([key], cost_only=True)
        self.assertEqual(self.host.rows[key].bill["monthly_fen"], 346400)
        final = self.replenish()
        self.assertEqual([original[k] for k in keys(final["items"])], ["H07", "H05", "H08"])
        self.assertFalse(final["pending"])

    def test_exhausted_supply_cannot_reintroduce_rejected_home(self):
        host = self.host
        host.snapshot = replace(host.snapshot, listings={
            k: v for k, v in host.snapshot.listings.items() if k in {"H01", "H02", "H03", "H04", "H05"}})
        ids = keys(host.scout(5).output["candidates"])
        host.audit(ids)
        host.analyze(list(host.reviews))
        page = host.scout(5)
        self.assertTrue(page.output["exhausted"])
        self.assertFalse(page.output["candidates"])
        self.assertEqual(keys(host.rank()["items"]), ["H05"])
