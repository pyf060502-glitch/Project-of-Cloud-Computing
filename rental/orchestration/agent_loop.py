"""四个角色共用的单进程工作循环。一个收件事件对应一轮，单步只作一次决策。

回调属于宿主，按当前权限构造模型输入、执行工具和校验交付。
事务包含宿主在同一连接上的写入。回调可以投递消息，不能提交事务或递归调度。
"""

import json
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from typing import Callable, Collection, Iterator

from rental.schemas import Role


def _encode(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _identifier(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


@contextmanager
def _atomic(db: sqlite3.Connection) -> Iterator[None]:
    # SAVEPOINT 也适用于调用者已开启事务的情况，不能用 executescript 或 commit。
    db.execute("SAVEPOINT agent_loop")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO agent_loop")
        raise
    finally:
        db.execute("RELEASE agent_loop")


class AgentLoop:
    """由宿主绑定角色、系统指令和能力。模型只能提议 calls、wait 或 result。"""

    def __init__(self, db: sqlite3.Connection, session_id: str, *,
                 context: Callable[[dict], dict], decide: Callable[[dict, dict], dict],
                 execute: Callable[[dict, str, dict, str], dict],
                 finish: Callable[[dict, dict], dict | None],
                 max_steps: int = 64, audit_steps: int | None = None,
                 audit_task_id: str | None = None, max_turn_steps: int = 12,
                 max_batch: int = 16, control_tools: Collection[str] = ()):
        if not _identifier(session_id) or (audit_task_id is not None and not _identifier(audit_task_id)):
            raise ValueError("INVALID_ID")
        if not all(type(x) is int and x > 0 for x in (max_steps, max_turn_steps, max_batch)):
            raise ValueError("INVALID_LIMIT")
        if audit_steps is None:
            audit_steps = max_steps // 4
        if type(audit_steps) is not int or not 0 <= audit_steps <= max_steps:
            raise ValueError("INVALID_RESERVE")
        self.db, self.session_id = db, session_id
        self.context, self.decide = context, decide
        self.execute, self.finish = execute, finish
        self.control_tools = frozenset(control_tools)
        self._running = False
        with _atomic(db):
            db.execute("""CREATE TABLE IF NOT EXISTS agent_sessions (
                session_id TEXT PRIMARY KEY, max_steps INTEGER NOT NULL,
                audit_steps INTEGER NOT NULL, audit_task_id TEXT,
                max_turn_steps INTEGER NOT NULL, max_batch INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_inbox (
                seq INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
                task_id TEXT NOT NULL, event_id TEXT NOT NULL, priority INTEGER NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'RUNNABLE',
                step INTEGER NOT NULL DEFAULT 0, calls TEXT NOT NULL DEFAULT '{}',
                feedback TEXT, UNIQUE(session_id, role, task_id, event_id))""")
            db.execute("INSERT OR IGNORE INTO agent_sessions VALUES (?,?,?,?,?,?)",
                       (session_id, max_steps, audit_steps, audit_task_id, max_turn_steps, max_batch))
            # 恢复时沿用原来的任务身份与预算，不因进程重建而增加可用额度。
            (self.max_steps, self.audit_steps, self.audit_task_id,
             self.max_turn_steps, self.max_batch) = db.execute(
                """SELECT max_steps,audit_steps,audit_task_id,max_turn_steps,max_batch
                   FROM agent_sessions WHERE session_id=?""", (session_id,)).fetchone()

    def _protected(self, role: str, task_id: str) -> bool:
        return role == "Auditor" and self.audit_task_id in (None, task_id)

    def post(self, role: str, task_id: str, event_id: str, payload: dict, *, priority: int = 0) -> bool:
        """重复投递不唤醒、不覆盖原件。已取消的任务不能通过新事件恢复。"""
        role = Role(role).value
        if not _identifier(task_id) or not _identifier(event_id):
            raise ValueError("INVALID_ID")
        if not isinstance(payload, dict) or type(priority) is not int:
            raise ValueError("INVALID_EVENT")
        scope = self.session_id, role, task_id
        with _atomic(self.db):
            if self.db.execute("""SELECT 1 FROM agent_inbox
                    WHERE session_id=? AND role=? AND task_id=? AND status='CANCELLED'""",
                               scope).fetchone():
                return False
            added = self.db.execute("""INSERT OR IGNORE INTO agent_inbox
                (session_id,role,task_id,event_id,priority,payload) VALUES (?,?,?,?,?,?)""",
                                    (*scope, event_id, priority, _encode(payload))).rowcount
            if added:
                self._wake(scope)
            return bool(added)

    def _wake(self, scope: tuple[str, str, str]) -> None:
        self.db.execute("""UPDATE agent_inbox SET status='DONE'
            WHERE session_id=? AND role=? AND task_id=? AND status='WAITING'""", scope)

    def cancel(self, role: str, task_id: str) -> bool:
        """取消尚未结束的业务任务。独立监督任务不能被业务调度取消。"""
        role = Role(role).value
        if self._protected(role, task_id):
            return False
        with _atomic(self.db):
            return bool(self.db.execute("""UPDATE agent_inbox SET status='CANCELLED'
                WHERE session_id=? AND role=? AND task_id=? AND status IN ('RUNNABLE','WAITING')""",
                                        (self.session_id, role, task_id)).rowcount)

    def pending(self) -> list[dict]:
        """只返回调度元数据，模型可见范围另外由宿主审核。"""
        rows = self.db.execute("""SELECT role,task_id,event_id,status,step FROM agent_inbox
            WHERE session_id=? AND status IN ('RUNNABLE','WAITING','LIMIT')
            ORDER BY priority DESC, seq""", (self.session_id,))
        return [dict(role=r, task_id=t, event_id=e, status=s, step=n) for r, t, e, s, n in rows]

    def get_status(self) -> dict:
        """共用总预算。独立审核已用额度优先抵扣预留，余量允许所有角色使用。"""
        steps = audit_used = 0
        counts = {}
        for role, task_id, status, step in self.db.execute(
                "SELECT role,task_id,status,step FROM agent_inbox WHERE session_id=?", (self.session_id,)):
            steps += step
            if self._protected(role, task_id):
                audit_used += step
            counts[status] = counts.get(status, 0) + 1
        remaining = self.max_steps - steps
        return dict(steps=steps, max_steps=self.max_steps, audit_steps=self.audit_steps,
                    audit_used=audit_used, remaining=remaining,
                    remaining_business=remaining - max(0, self.audit_steps - audit_used), counts=counts)

    def run(self) -> list[dict]:
        """直到没有可运行事件即返回，等待用户或服务时不耗费模型轮次。"""
        trace = []
        while (record := self.step()) is not None:
            trace.append(record)
        return trace

    def step(self) -> dict | None:
        if self._running:
            raise RuntimeError("RECURSIVE_STEP")
        self._running = True
        try:
            with _atomic(self.db):
                return self._tick()
        finally:
            self._running = False

    def _tick(self) -> dict | None:
        row = self.db.execute("""SELECT seq,role,task_id,event_id,step,payload,calls,feedback
            FROM agent_inbox WHERE session_id=? AND status='RUNNABLE'
            ORDER BY priority DESC, seq LIMIT 1""", (self.session_id,)).fetchone()
        if row is None:
            return None
        seq, role, task_id, event_id, step, payload, saved, feedback = row
        self._wake((self.session_id, role, task_id))
        budget = self.get_status()
        left = budget["remaining" if self._protected(role, task_id) else "remaining_business"]
        trace = dict(role=role, task_id=task_id, event_id=event_id, step=step,
                     status="RUNNABLE", calls=[], error=None)
        if left <= 0:
            self.db.execute("UPDATE agent_inbox SET status='LIMIT' WHERE seq=?", (seq,))
            return dict(trace, status="LIMIT", error="STEP_BUDGET")

        calls = json.loads(saved)
        trace["step"] = step + 1
        turn = dict(role=role, task_id=task_id, event_id=event_id, step=step + 1,
                    payload=json.loads(payload), feedback=json.loads(feedback) if feedback else None,
                    observations=[dict(id=key, name=c["name"], result=deepcopy(c["result"]))
                                  for key, c in calls.items()])
        try:
            decision = self.decide(turn, self.context(turn))
            repair = self._apply(seq, turn, decision, calls, trace)
        except (ValueError, PermissionError) as exc:
            repair = {"error": str(exc)}
        if repair is not None:
            trace["error"] = repair.get("error", "INCOMPLETE")
        if trace["status"] == "RUNNABLE" and (left <= 1 or step + 1 >= self.max_turn_steps):
            trace.update(status="LIMIT", error="STEP_BUDGET" if left <= 1 else "TURN_BUDGET")
        # 回调期间发生的取消优先于模型决定。
        if self._cancelled(seq):
            trace["status"] = "CANCELLED"
        self.db.execute("""UPDATE agent_inbox SET step=step+1, calls=?, feedback=?, status=? WHERE seq=?""",
                        (_encode(calls), None if repair is None else _encode(repair), trace["status"], seq))
        return trace

    def _cancelled(self, seq: int) -> bool:
        return self.db.execute("SELECT status FROM agent_inbox WHERE seq=?", (seq,)).fetchone()[0] == "CANCELLED"

    def _apply(self, seq: int, turn: dict, decision: dict, calls: dict, trace: dict) -> dict | None:
        if self._cancelled(seq):
            return None
        if not isinstance(decision, dict) or len(decision) != 1:
            raise ValueError("EXPECTED_ONE_ACTION")
        if decision.get("wait") is True:
            trace["status"] = "WAITING"
            return None
        if isinstance(decision.get("result"), dict):
            with _atomic(self.db):
                repair = self.finish(turn, decision["result"])
            if repair is None:
                trace["status"] = "DONE"
            elif not isinstance(repair, dict):
                raise TypeError("INVALID_FINISH_RESPONSE")
            return repair

        batch = decision.get("calls")
        if not isinstance(batch, list) or not 1 <= len(batch) <= self.max_batch:
            raise ValueError("INVALID_BATCH")
        pending = {}
        for index, item in enumerate(batch):
            if not isinstance(item, dict) or set(item) != {"id", "name", "args"}:
                raise ValueError("INVALID_CALL")
            key, name, args = item["id"], item["name"], item["args"]
            if not _identifier(key) or not _identifier(name) or not isinstance(args, dict):
                raise ValueError("INVALID_CALL")
            if name in self.control_tools and index + 1 != len(batch):
                raise ValueError("CONTROL_MUST_BE_LAST")
            # 幂等检查需要区分 JSON 类型，无需在收件箱保留原始参数。
            digest = sha256(json.dumps(args, sort_keys=True, allow_nan=False).encode()).hexdigest()
            previous = calls.get(key) or pending.get(key)
            if previous:
                if previous["name"] != name or previous["digest"] != digest:
                    raise ValueError("CALL_ID_CONFLICT")
                continue
            pending[key] = dict(name=name, args=args, digest=digest)

        for key, item in pending.items():
            if self._cancelled(seq):
                break
            name, args = item["name"], item["args"]
            try:
                # 被拒的调用只回滚自己的写入，前面已核实的同批结果仍然有效。
                with _atomic(self.db):
                    result = self.execute(turn, name, deepcopy(args), key)
            except (ValueError, PermissionError) as exc:
                result = {"error": str(exc)}
            if not isinstance(result, dict):
                raise TypeError("INVALID_TOOL_RESPONSE")
            calls[key] = dict(name=name, digest=item["digest"], result=result)
            trace["calls"].append(name)
            if result.get("_wait") is True or result.get("_done") is True:
                trace["status"] = "WAITING" if result.get("_wait") is True else "DONE"
                break
        return None
