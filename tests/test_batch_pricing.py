"""P2-02 验收。全量、分页和安全截断都使用实际业务证据。"""

from dataclasses import replace
from datetime import timedelta
import unittest

from benchmark_batch import evaluate, expected_costs, inventory, session, signature, violations
from rental.adapters.demo import COMMUTE_PERIOD, load_snapshot
from rental.schemas import Constraints
from rental.tools.batch import Plan
from rental.tools.listings import demo_ads
from test_ranking import BASE, NOW, evaluate as existing_evaluate, rank, task


def ids(result):
    return [item["listing_id"] for item in result["recommendations"]]


class BatchPricingTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = load_snapshot()

    def test_original_ranking_and_repricing(self):
        expected = rank(existing_evaluate(self.snapshot, BASE, 1).values())
        engine = session()
        result = evaluate(self.snapshot, Plan(page_size=2, batch_size=1, max_batch=4), engine=engine)
        self.assertEqual(signature(result["ranking"]["items"]), signature(expected["items"]))
        self.assertGreater(result["stats"]["peak_batch"], 1)
        change = result["changes"]["H03"]
        self.assertEqual((change["before_fen"], change["after_fen"]), (311200, 346400))
        for field, basis in (("previous_ref", "PROVISIONAL"), ("cost_ref", "REVIEWED")):
            record = engine.evidence(change[field], now=NOW)
            self.assertEqual(record["result"]["data"]["basis"], basis)

    def test_pages_dedup_and_scope(self):
        scope = [(ad, "spec-" + ad.unit) for ad in demo_ads(self.snapshot)]
        plan = Plan(page_size=3)
        result = evaluate(self.snapshot, plan, scope=iter(scope[::-1] + scope[:2]))
        self.assertEqual(result["stats"]["duplicates"], 2)
        self.assertEqual(result["stats"]["pages"], 4)
        self.assertEqual(ids(result), ids(evaluate(self.snapshot, Plan(mode="full"))))
        with self.assertRaises(ValueError):
            evaluate(self.snapshot, plan, scope=scope + [(replace(scope[0][0], area="other"), "a")])
        with self.assertRaises(ValueError):
            evaluate(self.snapshot, plan, scope=[scope[0], (replace(scope[1][0], unit=scope[0][0].unit), "b")])
        self.assertEqual(ids(evaluate(self.snapshot, plan, scope=[])), [])

    def test_scales_and_cold_top(self):
        for size in (100, 500, 1000):
            data = inventory(size)
            self.assertEqual(len(data.listings), size)
            self.assertEqual(len(data.leases), size)
            self.assertEqual(len(data.commutes), 2*size)
        data = inventory(100, 54321)
        full = evaluate(data, Plan(mode="full"))
        batch = evaluate(data, Plan(page_size=11))
        top = evaluate(data, Plan(mode="top", target=3, batch_size=3))
        self.assertEqual(signature(full["ranking"]["items"]), signature(batch["ranking"]["items"]))
        self.assertEqual(signature(top["recommendations"]), signature(full["recommendations"][:3]))
        self.assertEqual(top["stop"], "BOUND")
        self.assertTrue(top["unprocessed"])
        self.assertFalse(violations(data, batch["ranking"]["items"]))
        self.assertEqual(set(expected_costs(data)), {r["listing_id"] for r in batch["ranking"]["items"]})
        self.assertLess(top["stats"]["tool_calls"], full["stats"]["tool_calls"])

    def test_ties_cannot_stop_or_drop_last_page(self):
        data = inventory(5)
        template = self.snapshot.listings["H07"]
        rows, leases, commutes = {}, {}, {}
        for key, row in data.listings.items():
            rows[key] = template.model_copy(update=dict(listing_id=key, lease_id=row.lease_id, rent_fen=210000))
            leases[key] = data.leases[key].model_copy(update=dict(clauses=(("1", "房东直租。"),)))
            index = key, "ZGC", COMMUTE_PERIOD
            commutes[index] = data.commutes[index].model_copy(update=dict(commute_min=12, fare_fen=300))
        data = replace(data, listings=rows, leases=leases, commutes=commutes)
        result = evaluate(data, Plan(mode="top", target=1, page_size=1, batch_size=1))
        self.assertEqual(result["stop"], "EXHAUSTED")
        self.assertEqual(ids(result), [min(rows)])
        self.assertEqual(len(result["ranking"]["items"]), len(rows))

    def test_future_task_and_revoked_scope(self):
        scope = [(ad, "spec-" + ad.unit) for ad in demo_ads(self.snapshot)]
        def future(role, inputs, refs):
            return task(role, inputs, BASE, 1, refs).model_copy(
                update={"at": (NOW + timedelta(seconds=1)).isoformat()})

        with self.assertRaises(ValueError):
            session().evaluate(self.snapshot, scope, Constraints(**BASE), version=1, now=NOW, issue=future)
        engine = session()
        first = evaluate(self.snapshot, Plan(), engine=engine)
        ref = first["changes"]["H03"]["cost_ref"]
        empty = evaluate(self.snapshot, Plan(), engine=engine, scope=[])
        self.assertEqual(empty["stats"]["cache_entries"], 0)
        with self.assertRaises(KeyError):
            engine.evidence(ref, now=NOW)

    def test_budget_exhaustion_and_resume(self):
        engine = session()
        result = evaluate(self.snapshot, Plan(call_budget=2), engine=engine)
        self.assertEqual(result["stats"]["tool_calls"], 2)
        self.assertFalse(result["top_complete"])
        self.assertTrue(result["unprocessed"])
        self.assertEqual(result["recommendations"], [])
        again = evaluate(self.snapshot, Plan(), engine=engine)
        self.assertTrue(again["stats"]["cache_hits"])
        self.assertEqual(ids(again), ids(evaluate(self.snapshot, Plan(mode="full"))))
        for invalid in (dict(target=0), dict(call_budget=-1), dict(page_size=False), dict(max_batch=1)):
            with self.assertRaises(ValueError):
                Plan(**invalid)

    def test_contract_revision_refills_after_correction(self):
        engine = session()
        initial = evaluate(self.snapshot, Plan(target=2), engine=engine)
        leases = dict(self.snapshot.leases)
        key = ids(initial)[0]
        leases[key] = leases[key].model_copy(update=dict(clauses=(("1", "签约时每月支付物业费400元。"),)))
        changed = replace(self.snapshot, leases=leases)
        revised = evaluate(changed, Plan(target=2), engine=engine)
        self.assertEqual(ids(revised), ids(initial)[1:] + ["H08"])
        self.assertEqual(revised["changes"][key]["after_fen"], 329200)
        self.assertEqual(revised["stats"]["calls"], {"read_clauses": 1, "check_rules": 1, "calculate_cost": 1})
        self.assertEqual(ids(revised), ids(evaluate(changed, Plan(mode="full", target=2))))

    def test_condition_dependencies_and_expiry(self):
        engine = session()
        def run(version, constraints, **kwargs):
            return evaluate(self.snapshot, Plan(mode="full"), version=version, constraints=constraints,
                            engine=engine, **kwargs)
        original = run(1, BASE)
        different = dict(BASE, preferences=["lift"])
        with self.assertRaises(ValueError):
            run(1, different)
        self.assertEqual(run(2, different)["stats"]["tool_calls"], 0)
        budget = dict(different, budget=dict(BASE["budget"], upfront_fen=1500000))
        self.assertEqual(set(run(3, budget)["stats"]["calls"]), {"calculate_cost"})
        moved = dict(budget, work=dict(BASE["work"], destination="望京"))
        result = run(4, moved)
        self.assertEqual(set(result["stats"]["calls"]), {"calculate_cost", "lookup_commute"})
        self.assertIn("H06", ids(result))
        self.assertNotIn("H07", ids(result))
        with self.assertRaises(ValueError):
            run(3, budget)
        later = NOW + timedelta(minutes=11)
        with self.assertRaises(ValueError):
            engine.evidence(result["changes"]["H03"]["cost_ref"], now=later)
        self.assertEqual(run(4, moved, now=later)["stats"]["tool_calls"], original["stats"]["tool_calls"])

    def test_stale_and_missing_data(self):
        snap = self.snapshot
        leases = dict(snap.leases)
        del leases["H07"]
        ads = [(replace(ad, expires=NOW) if ad.unit == "H05" else ad, "ref-" + ad.unit)
               for ad in demo_ads(snap)]
        routes = dict(snap.commutes)
        del routes["H08", "ZGC", COMMUTE_PERIOD]
        result = evaluate(replace(snap, leases=leases, commutes=routes), Plan(), scope=ads)
        self.assertTrue({"H05", "H07", "H08"} <= result["gaps"].keys())
        self.assertFalse(result["recommendations"])

    def test_free_days_and_unlimited_caps(self):
        requirements = dict(BASE, budget=dict(monthly_fen=None, upfront_fen=None),
                            work=dict(BASE["work"], days_per_month=0, commute_limit_min=None))
        full = evaluate(self.snapshot, Plan(mode="full"), constraints=requirements)
        top = evaluate(self.snapshot, Plan(mode="top", target=2, batch_size=1), constraints=requirements)
        self.assertEqual(signature(top["recommendations"]), signature(full["ranking"]["items"][:2]))
        amounts = {r["listing_id"]: r["monthly_fen"] for r in full["ranking"]["items"]}
        self.assertEqual(amounts["H05"], 288000)

    def test_no_assumed_symmetric_or_unverified_scope(self):
        snap = self.snapshot
        routes = dict(snap.commutes)
        index = "H07", "ZGC", COMMUTE_PERIOD
        routes[index] = routes[index].model_copy(update={"symmetric": False})
        self.assertIn("H07", evaluate(replace(snap, commutes=routes), Plan())["gaps"])
        with self.assertRaises(ValueError):
            evaluate(snap, Plan(), constraints=dict(BASE, amenities=[
                dict(category="药店", required=True, stay_min=3)]))
        with self.assertRaises(ValueError):
            session().evaluate(snap, [(demo_ads(snap)[0], "")], Constraints(**BASE),
                               version=1, now=NOW, issue=None)
