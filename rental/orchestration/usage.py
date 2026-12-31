"""一次会话的模块使用日志。只接受内部事件名、编号、计数和枚举。"""

import json
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from time import monotonic
from typing import Iterator, TextIO


class UsageLog:
    def __init__(self, session_id: str):
        self._session_id = session_id
        self._started = monotonic()
        self._entries: list[dict] = []
        self._stream: TextIO | None = None

    @contextmanager
    def export(self, path: Path | None) -> Iterator[None]:
        """只导出此区间内的新事件，独占创建文件，异常退出也释放句柄。"""
        if path is None:
            yield
            return
        if self._stream is not None:
            raise ValueError("当前会话已在写入使用日志")
        with path.open("x", encoding="utf-8") as stream:
            self._stream = stream
            try:
                yield
            finally:
                self._stream = None

    def record(self, module: str, event: str, version: int, *, task_id: str | None = None,
               role: str | None = None, action: str | None = None, status: str | None = None,
               **counts: int) -> None:
        if any(type(value) is not int or value < 0 for value in counts.values()):
            raise ValueError("日志统计只允许非负整数")
        row = dict(session_id=self._session_id, seq=len(self._entries) + 1,
                   elapsed_ms=round((monotonic() - self._started) * 1000),
                   module=module, event=event, version=version)
        for key, value in (("task_id", task_id), ("role", role), ("action", action), ("status", status)):
            if value is not None:
                row[key] = value
        if counts:
            row["counts"] = counts
        self._entries.append(row)
        if self._stream is not None:
            print(json.dumps(row, ensure_ascii=False), file=self._stream, flush=True)

    def snapshot(self) -> list[dict]:
        return deepcopy(self._entries)
