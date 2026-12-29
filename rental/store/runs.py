"""本地审计回放。只归档调用方已筛选的最终报告，不恢复运行中的任务。"""

import json
import sqlite3


class RunStore:
    def __init__(self, path: str):
        self._path = path

    def __enter__(self) -> "RunStore":
        self._db = sqlite3.connect(self._path)
        try:
            self._db.execute("CREATE TABLE IF NOT EXISTS run_reports ("
                             "session_id TEXT PRIMARY KEY NOT NULL, report TEXT NOT NULL)")
        except sqlite3.Error:
            self._db.close()
            raise
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._db.close()

    def _read(self, session_id: str) -> str:
        row = self._db.execute("SELECT report FROM run_reports WHERE session_id = ?",
                               (session_id,)).fetchone()
        if row is None:
            raise KeyError(session_id)
        return row[0]

    def save(self, session_id: str, report: dict) -> None:
        data = json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO run_reports (session_id, report) VALUES (?, ?) "
                "ON CONFLICT(session_id) DO NOTHING", (session_id, data))
            if cursor.rowcount == 0 and self._read(session_id) != data:
                raise ValueError("该会话已有不同的运行报告，无法覆盖")

    def load(self, session_id: str) -> dict:
        return json.loads(self._read(session_id))
