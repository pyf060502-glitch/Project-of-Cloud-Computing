"""用实际工具生成八套房的排序输入，验收答案只在测试中出现。"""

import random
import unittest
from dataclasses import replace
from datetime import datetime
from uuid import uuid4

from rental.adapters.demo import load_snapshot
from rental.ranking import RankingTools, rank_candidates
from rental.schemas import Constraints, Message, RankingCandidate, RankingClaim, ToolCall
from rental.tools.clauses import ClauseTools
from rental.tools.cost import CostTools
from rental.tools.transit import TransitTools
from rental.tools.listings import ScoutTools, demo_ads
import test_listings as scout

NOW = datetime.fromisoformat("2027-01-08T18:01:00+08:00")
SESSION = "ranking"
BASE = dict(home=dict(rental_type="整租", bedrooms=1, private_bath=True, move_in="2027-02-01"),
            work=dict(destination="中关村", days_per_month=22, commute_limit_min=45),
            budget=dict(monthly_fen=320000, upfront_fen=1000000), preferences=["kitchen", "lift"])


def task(role, inputs, constraints, version, refs=()):
    return Message(protocol_version="1.0", session_id=SESSION, task_id=uuid4().hex, seq=1,
                   message_id="M1", constraint_version=version, type="TASK", at=NOW.isoformat(),
                   sender="Host", recipient=role, reply_to=None, payload=dict(
                       goal="核对当前房源", constraints=constraints, evidence_refs=list(refs),
                       budget_left=dict(dispatches=20, tool_calls=60, deadline="2027-01-08T18:05:00+08:00"),
                       input=inputs))


def invoke(tools, name, **args):
    msg = tools.task
    request = ToolCall(session_id=msg.session_id, task_id=msg.task_id, role=msg.recipient,
                       name=name, args=args, constraint_version=msg.constraint_version, call_id=uuid4().hex)
    result = tools.handlers[name](request)
    result.check_call(request)
    return result


def verified(*refs):
    return RankingClaim(state="VERIFIED", evidence_refs=list(refs))


def evaluate(snapshot, constraints, version):
    inputs = dict(listing_ids=list(snapshot.listings), document_refs=[], reply_refs=[], claim_refs=[])
    auditor = ClauseTools(task("Auditor", inputs, constraints, version), snapshot, clock=lambda: NOW)
    rows = {}
    for key, listing in snapshot.listings.items():
        read = invoke(auditor, "read_clauses", listing_id=key, lease_id=listing.lease_id)
        check = invoke(auditor, "check_rules", listing_id=key, rule_version="demo-v1",
                       evidence_refs=read.evidence_refs)
        common = dict(listing=listing, session_id=SESSION, constraint_version=version,
                      spec_eval=verified(f"row-{listing.source_row}"), review=check.data["review"])
        if check.data["verdict"] == "BLOCK":
            rows[key] = RankingCandidate(**common, risk_eval=RankingClaim(
                state="REJECTED", evidence_refs=check.evidence_refs))
            continue
        review = auditor.fee_review(check.data["audit_ref"],
                                    expires_at=NOW.replace(hour=19))
        fee_ids = [f.fee_id for f in review.fees]
        analyst = task("Analyst", dict(listing_ids=[key], checks=["TRIP", "COST"], fee_refs=fee_ids),
                       constraints, version, review.evidence_refs)
        transit = TransitTools(analyst, snapshot)
        trip = invoke(transit, "lookup_commute", listing_id=key, period="WEEKDAY-AM",
                      destination=constraints["work"]["destination"])
        ref = trip.data["record_id"]
        costs = CostTools(analyst, snapshot, fares=transit.fares, clock=lambda: NOW, reviews=[review])
        bill = invoke(costs, "calculate_cost", listing_id=key, fee_refs=fee_ids,
                      travel_days=[dict(days=22, outbound_ref=ref, inbound_ref=ref)])
        rows[key] = RankingCandidate(**common, cost_eval=verified(*bill.evidence_refs, ref),
                                     risk_eval=verified(*review.evidence_refs), bill=bill.data,
                                     commutes=(transit.fares[ref],))
    return rows


def rank(rows, constraints=BASE, version=1, **kwargs):
    return rank_candidates(rows, Constraints(**constraints), session_id=SESSION,
                           constraint_version=version, now=NOW, **kwargs)


def shuffled_snapshot(source, size, seed):
    """生成新挂牌并同步重建房号、合同和票价关联，返回原型映射供断言使用。"""
    rng = random.Random(seed)
    ids = [f"R{n}" for n in rng.sample(range(10000, 99999), size)]
    templates = sorted(source.listings)
    pairs = [(key, templates[i % len(templates)]) for i, key in enumerate(ids)]
    rng.shuffle(pairs)
    listings, leases, commutes, raw = {}, {}, {}, {}
    for index, (key, old) in enumerate(pairs, 2):
        identity = dict(listing_id=key, lease_id=f"L-{key}")
        listings[key] = source.listings[old].model_copy(update=dict(identity, source_row=index))
        leases[key] = source.leases[old].model_copy(update=identity)
        raw[key] = dict(source.raw_rows[old], **identity)
        for (owner, dest, period), fare in source.commutes.items():
            if owner == old:
                commutes[key, dest, period] = fare.model_copy(update=dict(
                    listing_id=key, record_id=f"{key}:{dest}:{period}"))
    return replace(source, listings=listings, leases=leases, commutes=commutes,
                   raw_rows=raw, reviews={}), dict(pairs)


class RankingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = load_snapshot()
        cls.rows = evaluate(cls.snapshot, BASE, 1)
        cls.best = cls.rows["H07"]

    def test_random_ids_and_non_demo_sizes(self):
        def outcomes(result):
            return {item["listing_id"]: (group, item.get("score"), item.get("monthly_fen"),
                                         item.get("upfront_fen"), item.get("commute_min"))
                    for group in ("items", "excluded", "pending") for item in result[group]}

        expected = outcomes(rank(self.rows.values()))
        for size in (1, 5, 13, 53):
            for seed in (17, 109):
                with self.subTest(size=size, seed=seed):
                    snapshot, originals = shuffled_snapshot(self.snapshot, size, seed)
                    rows = {}
                    tools = ScoutTools(scout.task(), demo_ads(snapshot), clock=lambda: NOW)
                    params = scout.search(limit=5)
                    # 用真实检索页驱动核验，限制页数以便发现游标循环。
                    for _ in range((size + 4) // 5):
                        page = scout.call(tools, "search_listings", **params)
                        ids = scout.ids(page)
                        self.assertEqual(len(set(ids)), len(ids))
                        self.assertTrue(set(ids).isdisjoint(rows))
                        batch = replace(snapshot, listings={k: snapshot.listings[k] for k in ids})
                        rows.update(evaluate(batch, BASE, 1))
                        if not page.data["next_cursor"]:
                            break
                        params["cursor"] = page.data["next_cursor"]
                    self.assertFalse(page.data["next_cursor"])
                    result = rank(rows.values())
                    self.assertEqual(outcomes(result), {k: expected[v] for k, v in originals.items()})
                    items = result["items"]
                    keys = [(-r["score"], r["monthly_fen"], r["commute_min"], r["listing_id"])
                            for r in items]
                    self.assertEqual(keys, sorted(keys))
                    self.assertEqual(items, rank(reversed(list(rows.values())))["items"])

    def test_invalid_inputs_cannot_inflate_scores(self):
        row = self.best
        for field, value in (("monthly_fen", True), ("items_fen", []),
                             ("applied_fee_ids", [{}]), ("upfront_fen", 536000.0)):
            with self.subTest(field=field):
                invalid = row.model_copy(update=dict(bill={**row.bill, field: value}))
                result = rank([invalid, self.rows["H05"]])
                self.assertEqual([item["listing_id"] for item in result["items"]], ["H05"])
                self.assertEqual([item["listing_id"] for item in result["pending"]], ["H07"])
        for weight in (True, 0, -1, float("nan")):
            with self.subTest(weight=weight), self.assertRaises(ValueError):
                rank([row], preference_weights={"lift": weight, "kitchen": 1})

    def test_two_destinations(self):
        changed = dict(BASE, work=dict(BASE["work"], destination="望京"),
                       budget=dict(BASE["budget"], upfront_fen=1500000))
        first = rank(reversed(list(self.rows.values())))
        second = rank(evaluate(self.snapshot, changed, 2).values(), changed, 2)
        for result, expected in ((first, [("H07", 75.48), ("H05", 48.28), ("H08", 31.48)]),
                                 (second, [("H06", 83.88), ("H01", 53.48), ("H05", 44.28)])):
            self.assertEqual([(i["listing_id"], i["score"]) for i in result["items"]], expected)
            self.assertFalse(result["pending"])
            blocked = next(i for i in result["excluded"] if i["listing_id"] == "H02")
            self.assertEqual(blocked["rule_ids"], ["R02", "R03"])
        self.assertEqual(first["items"][1]["inspection_fields"], ["sunlight", "soundproofing"])
        reasons = {r["listing_id"]: str(r["reasons"]) for r in first["excluded"]}
        for key, reason in (("H01", "1400.00"), ("H03", "264.00"), ("H04", "3 分钟")):
            self.assertIn(reason, reasons[key])

    def test_no_soft_preferences_and_no_limits(self):
        item = rank([self.best], dict(BASE, preferences=[]))["items"][0]
        self.assertEqual(item["score"], 67.31)
        unlimited = dict(BASE, budget=dict(monthly_fen=None, upfront_fen=None),
                         work=dict(BASE["work"], commute_limit_min=None))
        item = rank([self.best], unlimited)["items"][0]
        self.assertEqual(item["score"], 100)
        self.assertNotIn("commute", item["components"])
        self.assertTrue(rank([self.best], dict(BASE, budget={}))["pending"])

    def test_hard_limits_and_preferences(self):
        exact = dict(BASE, budget=dict(monthly_fen=289200, upfront_fen=536000),
                     work=dict(BASE["work"], commute_limit_min=28), preferences=["lift"])
        item = rank([self.best], exact)["items"][0]
        self.assertEqual(item["score"], 40)
        self.assertEqual(item["components"]["preferences"], 25)
        self.assertTrue(rank([self.rows["H08"]], required_features=["kitchen"])["excluded"])
        changed = dict(BASE, home=dict(BASE["home"], move_in="2027-01-31"))
        self.assertTrue(rank([self.best], changed)["excluded"])

    def test_stale_or_incomplete(self):
        row = self.best
        for change in (dict(spec_eval=None), dict(cost_eval=None), dict(risk_eval=None),
                       dict(constraint_version=2), dict(expires_at=NOW),
                       dict(bill=dict(row.bill, basis="PROVISIONAL")), dict(commutes=()),
                       dict(bill=dict(row.bill, applied_fee_ids=["old"])),
                       dict(listing=row.listing.model_copy(update={"missing_fields": ("private_bath",)})),
                       dict(commutes=(row.commutes[0].model_copy(update={"fare_fen": None}),))):
            with self.subTest(change=change):
                result = rank([row.model_copy(update=change)])
                self.assertTrue(result["pending"])
                self.assertFalse(result["items"])
        self.assertTrue(rank([row], dict(BASE, work=dict(BASE["work"], destination="望京")))["pending"])

    def test_inconsistent_bill_is_not_ranked(self):
        bill = self.best.bill
        for change in (dict(monthly_fen=1), dict(upfront_fen=-1),
                       dict(items_fen={}), dict(upfront_items_fen={"deposit": bill["upfront_fen"]}),
                       dict(assumptions=None), dict(applied_fee_ids=None)):
            with self.subTest(change=change):
                row = self.best.model_copy(update={"bill": dict(bill, **change)})
                result = rank([row])
                self.assertFalse(result["items"])
                self.assertTrue(result["pending"])

    def test_alias_and_down_listing(self):
        aliases = self.best.model_copy(update={"canonical_id": "main"})
        inactive = self.best.model_copy(update={"listing": self.best.listing.model_copy(
            update={"state": "UNAVAILABLE"})})
        for row in (aliases, inactive):
            self.assertTrue(rank([row])["excluded"])
        with self.assertRaises(ValueError):
            rank([self.best, self.best])

    def test_ties_and_unrounded_scores(self):
        def clone(key, cost):
            row = self.best
            # 保留一分钱的分差，同时使挂牌、分项和合计一致。
            utilities = row.listing.utilities_fen + cost - row.bill["monthly_fen"]
            items = dict(row.bill["items_fen"], utilities_estimate=utilities)
            return RankingCandidate(
                listing=row.listing.model_copy(update={"listing_id": key, "utilities_fen": utilities}), session_id=SESSION,
                constraint_version=1, spec_eval=row.spec_eval, cost_eval=row.cost_eval,
                risk_eval=row.risk_eval, review=dict(row.review, listing_id=key),
                bill=dict(row.bill, listing_id=key, monthly_fen=cost, items_fen=items),
                commutes=(row.commutes[0].model_copy(update={"listing_id": key}),))
        result = rank([clone("Z", 289200), clone("B", 289201), clone("A", 289201)])
        self.assertEqual([i["listing_id"] for i in result["items"]], ["Z", "A", "B"])
        self.assertEqual(len({i["score"] for i in result["items"]}), 1)

    def test_required_amenity_and_stop(self):
        need = dict(category="生鲜蔬菜", stay_min=8, required=True)
        constraints = dict(BASE, amenities=[need], routine=dict(
            depart_at=NOW.isoformat(), modes=["WALK"], limit_scope="WITH_STOP"))
        self.assertTrue(rank([self.best], constraints)["pending"])
        trip = dict(state="USABLE", trip_ref="T1", commute_min=28, via_min=40,
                    destination="ZGC", listing_id="H07", source_version="demo-v1",
                    amenities=[dict(need, state="USABLE")])
        claim = verified(*self.best.cost_eval.evidence_refs, "T1")
        row = self.best.model_copy(update={"trips": (trip,), "cost_eval": claim})
        self.assertEqual(rank([row], constraints)["items"][0]["commute_min"], 40)
        trip["amenities"][0]["state"] = "UNUSABLE"
        self.assertTrue(rank([row], constraints)["excluded"])

    def test_coordinator_scope(self):
        msg = task("Coordinator", dict(observations=[], open_issue_ids=[], eligible_ids=[],
                                       allowed_actions=["STOP"], locked_request_ids=[]), BASE, 1)
        tools = RankingTools(msg, self.rows.values(), clock=lambda: NOW)
        def run(*ids):
            return invoke(tools, "rank_candidates", listing_ids=list(ids))
        self.assertEqual(run("H03", "H02").status, "EMPTY")
        self.assertEqual(run("unauthorized").status, "ERROR")
        result = run("H08", "H07")
        self.assertEqual(result.data["items"][0]["listing_id"], "H07")
        self.assertIn(result.evidence_refs[0], tools.evidence)

    def test_mixed_pending_and_rejected(self):
        stale = self.best.model_copy(update={"cost_eval": verified("old-bill")})
        report = rank([stale, self.rows["H02"], self.rows["H05"]])
        self.assertEqual([r["listing_id"] for r in report["pending"]], ["H07"])
        self.assertEqual([r["listing_id"] for r in report["items"]], ["H05"])
        self.assertIn("转租缺少书面授权", str(report["excluded"][0]["reasons"]))
        with self.assertRaises(ValueError):
            rank([self.best.model_copy(update={"session_id": "other"})])

    def test_soft_facilities_share_preference_score(self):
        constraints = dict(BASE, amenities=[dict(category="药店", stay_min=5, required=False)])
        item = rank([self.best], constraints,
                    preference_weights={"kitchen": 2, "lift": 1, "药店": 2})["items"][0]
        self.assertEqual(item["components"]["preferences"], 15)
        self.assertEqual(item["unmet_preferences"], ["药店"])
        with self.assertRaises(ValueError):
            rank([self.best], constraints, preference_weights={"kitchen": 2})

    def test_wrong_listing_cannot_supply_review(self):
        with self.assertRaises(ValueError):
            RankingCandidate(session_id=SESSION, constraint_version=1, listing=self.best.listing,
                             review=self.rows["H02"].review)

    def test_longer_direction_controls_score(self):
        first = self.best.commutes[0]
        second = first.model_copy(update=dict(record_id="return", direction="INBOUND", commute_min=43))
        row = self.best.model_copy(update=dict(commutes=(first, second),
                                   cost_eval=verified(*self.best.cost_eval.evidence_refs, "return")))
        self.assertEqual(rank([row])["items"][0]["components"]["commute"], 2)
