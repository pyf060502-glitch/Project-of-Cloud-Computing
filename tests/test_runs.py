import tempfile
import unittest
from pathlib import Path

from rental.store.runs import RunStore


class RunStoreTests(unittest.TestCase):
    def test_reopen_and_replay(self):
        report = {"status": "完成", "items": [{"name": "松风里", "monthly_fen": 289200}]}
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "runs.sqlite")
            with RunStore(path) as store:
                store.save("one", report)
            with RunStore(path) as store:
                store.save("one", {"items": report["items"], "status": "完成"})
                self.assertEqual(store.load("one"), report)

    def test_reject_overwrite_and_isolate_sessions(self):
        with RunStore(":memory:") as store:
            store.save("one", {"result": 1})
            with self.assertRaises(ValueError):
                store.save("one", {"result": 2})
            with self.assertRaises(KeyError):
                store.load("two")
            store.save("two", {"result": 2})
            self.assertEqual(store.load("one"), {"result": 1})
            self.assertEqual(store.load("two"), {"result": 2})
