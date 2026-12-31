"""使用日志只保存可关联的运行元数据，支持 JSONL 和 SQLite 回放。"""

import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from rental.__main__ import main
from rental.application import create_harness


class UsageLogTests(unittest.TestCase):
    def test_module_events_correlate_with_tasks_and_avoid_payloads(self):
        h = create_harness()
        report = h.run()
        log = report["usage_log"]
        self.assertEqual({row["module"] for row in log}, {"planning", "memory", "context"})
        self.assertEqual([row["seq"] for row in log], list(range(1, len(log) + 1)))
        self.assertEqual({row["session_id"] for row in log}, {report["session_id"]})
        self.assertEqual(log[-1]["status"], "COMPLETE")
        contexts = [row for row in log if row["module"] == "context"]
        expected = [(task.task_id, task.recipient) for task in h.host.messages if task.type == "TASK"]
        self.assertEqual([(row["task_id"], row["role"]) for row in contexts], expected)
        reused = {row["task_id"]: row["counts"]["fares"] for row in log if row["event"] == "reuse_commute"}
        self.assertEqual(reused[report["trace"][3]["task_id"]], 1)
        for item in log:
            self.assertTrue(set(item) <= {"session_id", "seq", "elapsed_ms", "module", "event", "version",
                                          "task_id", "role", "action", "status", "counts"})
            self.assertTrue(all(type(n) is int for n in item.get("counts", {}).values()))
        for private in ("中关村", "H03", "monthly_fen", "联系方式", "system_prompt"):
            self.assertNotIn(private, json.dumps(log, ensure_ascii=False))

    def test_blocked_or_finished_run_has_one_stop_and_no_extra_calls(self):
        h = create_harness(max_steps=0)
        log = h.run()["usage_log"]
        self.assertEqual((log[-1]["event"], log[-1]["status"]), ("stopped", "BLOCKED"))
        self.assertEqual(h.run()["usage_log"], log)
        self.assertFalse(h.host.calls)

    def test_log_does_not_include_model_exception(self):
        h = create_harness()
        with patch.object(h.coordinator, "choose", side_effect=TimeoutError("private-provider-message")):
            log = h.run()["usage_log"]
        self.assertEqual(log[-1]["status"], "BLOCKED")
        self.assertNotIn("private-provider-message", str(log))

    def test_cli_file_and_sqlite_match_report_and_refuse_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.jsonl"
            db = str(Path(folder) / "run.sqlite3")
            args = ["rental", "find", "--usage-log", str(path), "--db", db, "--json"]
            with patch("sys.argv", args), redirect_stdout(StringIO()) as output:
                self.assertEqual(main(), 0)
            report = json.loads(output.getvalue())
            raw = path.read_text(encoding="utf-8")
            self.assertEqual([json.loads(line) for line in raw.splitlines()], report["usage_log"])
            replay = ["rental", "replay", report["session_id"], "--db", db, "--json"]
            with patch("sys.argv", replay), redirect_stdout(StringIO()) as output:
                self.assertEqual(main(), 0)
            self.assertEqual(report, json.loads(output.getvalue()))
            with patch("sys.argv", args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                main()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_reject_same_file_for_log_and_database(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "same"
            args = ["rental", "find", "--usage-log", str(path), "--db", str(path)]
            with patch("sys.argv", args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                main()
            self.assertEqual(error.exception.code, 2)
            self.assertFalse(path.exists())
