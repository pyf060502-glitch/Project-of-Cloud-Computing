import csv
import json
import tempfile
import unittest
from pathlib import Path

from rental.adapters.demo import DOCS, load_demo, load_snapshot


class DemoTests(unittest.TestCase):
    def test_snapshot(self):
        snapshot = load_snapshot()
        self.assertEqual(snapshot.source_version, "demo-v1")
        self.assertEqual(len(snapshot.listings), 8)
        self.assertEqual(len(snapshot.leases), 8)
        self.assertEqual(len(snapshot.commutes), 16)
        for key, listing in snapshot.listings.items():
            self.assertEqual(listing.lease_id, snapshot.leases[key].lease_id)
            self.assertEqual(listing.source_version, snapshot.source_version)
            self.assertEqual(listing.source_id, "DEMO")
            self.assertIsNotNone(listing.observed_at.utcoffset())
            self.assertEqual(listing.available_from.isoformat(), "2027-02-01")
            self.assertTrue(listing.spec.private_bath)
            self.assertIsNone(listing.place_id)
        h03 = snapshot.listings["H03"]
        self.assertEqual((h03.rent_fen, h03.utilities_fen, h03.broker_fen), (290000, 8000, 0))
        self.assertEqual(h03.source_row, 4)
        self.assertEqual(snapshot.raw_rows["H03"]["rent_yuan"], "2900")
        self.assertEqual(snapshot.listings["H01"].broker_fen, 100000)
        self.assertFalse(snapshot.listings["H01"].spec.lift)
        self.assertIsNone(snapshot.listings["H05"].spec.sunlight)
        self.assertIn("soundproofing", snapshot.listings["H05"].missing_fields)

    def test_routes_and_evidence(self):
        snapshot = load_snapshot()
        for destination, duration in (("ZGC", 40), ("WJ", 35)):
            row = snapshot.commutes["H03", destination, "WEEKDAY-AM"]
            self.assertEqual((row.commute_min, row.fare_fen), (duration, 300))
        self.assertNotIn(("H03", "ZGC", "NIGHT"), snapshot.commutes)
        self.assertIn("8%", dict(snapshot.leases["H03"].clauses)["7"])
        self.assertIn("两年前", snapshot.reviews["H01"].text)
        self.assertFalse(hasattr(snapshot.leases["H01"], "review"))
        with self.assertRaises(TypeError):
            snapshot.raw_rows["H03"]["rent_yuan"] = "0"
        with self.assertRaises(ValueError):
            snapshot.listings["H03"].rent_fen = 0


class ImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.housing = self.root / "05-房源数据与质量排序"
        self.housing.mkdir()
        self.visits = self.root / "06-预约与行程"
        self.visits.mkdir()
        self.rows, self.leases, self.booking = load_demo(DOCS)

    def read(self):
        with (self.housing / "房源样例.csv").open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=self.rows[0].keys())
            writer.writeheader()
            writer.writerows(self.rows)
        data = {"dataset_version": "demo-v1", "leases": self.leases}
        (self.housing / "条款样例.json").write_text(json.dumps(data), encoding="utf-8")
        (self.visits / "预约样例.json").write_text(json.dumps(self.booking), encoding="utf-8")
        return load_snapshot(self.root)

    def test_rounding_and_unknowns(self):
        self.rows[0].update(rent_yuan=" 101.005 ", broker_yuan="", utilities_yuan="0",
                            kitchen=" ", fare_oneway_yuan="", wangjing_min="")
        self.leases[0]["clauses"] = {}
        s = self.read()
        item = s.listings["H01"]
        self.assertEqual(item.rent_fen, 10101)
        self.assertEqual(item.utilities_fen, 0)
        self.assertIsNone(item.broker_fen)
        self.assertIsNone(item.spec.kitchen)
        self.assertIn("broker_fen", item.missing_fields)
        self.assertEqual(s.leases["H01"].missing_fields, ("clauses",))
        self.assertEqual(s.commutes["H01", "WJ", "WEEKDAY-AM"].missing_fields,
                         ("commute_min", "fare_fen"))

    def test_invalid_row_does_not_change_previous_snapshot(self):
        previous = self.read()
        original = self.rows[0]
        for key, value in (("rent_yuan", "-0.01"), ("broker_yuan", "NaN"),
                           ("deposit_months", "1.1"), ("wangjing_min", "-5"), ("lift", "2")):
            self.rows[0] = {**original, key: value}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"H01.*{key}"):
                self.read()
        self.assertEqual(previous.listings["H01"].rent_fen, 260000)

    def test_integrity(self):
        for obj, key, value in (
            (self.rows[0], "listing_id", "H02"), (self.rows[0], "lease_id", "L02"),
            (self.leases[0], "listing_id", "H02"), (self.leases[0], "clauses", {"1": 123}),
            (self.booking, "dataset_version", "demo-v2"), (self.booking, "provider_mode", "live"),
            (self.booking["slots"][0], "listing_id", "unknown"),
            (self.booking["slots"][0], "slot_id", "S2"),
            (self.booking, "clock", "2027-01-08T18:00:00"),
            (self.booking["visit"], "return_by", self.booking["visit"]["start"]),
        ):
            before = obj[key]
            obj[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.read()
            obj[key] = before
