"""单进程宿主的任务授权簿。与收件箱、检查点共用调用方的 SQLite 事务。

宿主绑定身份、角色上限和实际访问对象。模型只提供理由与期望范围。
未列出的对象和字段均不可访问，空集合表示此次调用不接触该维度的资料。
"""

import json
import sqlite3
from collections.abc import Callable, Iterable
from datetime import datetime
from uuid import uuid4

from rental.schemas import Role

Names = Iterable[str]
_PENDING = {"PENDING_REVIEW", "PENDING_USER", "NEEDS_INFO"}


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise PermissionError(reason)


def _text(value: str) -> str:
    _require(isinstance(value, str) and bool(value.strip()), "EMPTY_VALUE")
    return value


def _names(values: Names) -> list[str]:
    _require(isinstance(values, Iterable) and not isinstance(values, (str, bytes, dict)), "INVALID_LIST")
    return sorted({_text(v) for v in values})


def _time(dt: datetime) -> float:
    if dt.utcoffset() is None:
        raise ValueError("时钟与截止时间必须带时区")
    return dt.timestamp()


def _within(scope: dict, objects: Names, fields: Names) -> bool:
    return set(objects).issubset(scope["objects"]) and set(fields).issubset(scope["fields"])


class PermissionManager:
    """宿主专用。register 的上限来自可信配置，delegate 的初始权限可由管家提议。"""

    def __init__(self, db: sqlite3.Connection, session_id: str, *,
                 clock: Callable[[], datetime], user_id: str = "local"):
        self.db, self.session_id = db, _text(session_id)
        self.clock, self.user_id = clock, _text(user_id)
        # 不用 executescript，避免隐式提交宿主尚未完成的状态变更。
        db.execute("""CREATE TABLE IF NOT EXISTS permission_state (
            session_id TEXT, kind TEXT, item_id TEXT, data TEXT NOT NULL,
            PRIMARY KEY(session_id, kind, item_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS permission_events (
            seq INTEGER PRIMARY KEY, session_id TEXT, at REAL, event TEXT, task_id TEXT,
            capability TEXT, item_id TEXT)""")
        owner = self._read("owner", "user")
        if owner is None:
            self._save("owner", "user", {"user_id": self.user_id})
        else:
            _require(owner["user_id"] == self.user_id, "WRONG_OWNER")

    def _now(self) -> float:
        return _time(self.clock())

    def _read(self, kind: str, key: str) -> dict | None:
        row = self.db.execute("SELECT data FROM permission_state WHERE session_id=? AND kind=? AND item_id=?",
                              (self.session_id, kind, _text(key))).fetchone()
        return json.loads(row[0]) if row else None

    def _rows(self, kind: str) -> list[dict]:
        rows = self.db.execute("SELECT data FROM permission_state WHERE session_id=? AND kind=? ORDER BY rowid",
                               (self.session_id, kind))
        return [json.loads(row[0]) for row in rows]

    def _save(self, kind: str, key: str, data: dict) -> None:
        self.db.execute("""INSERT INTO permission_state VALUES (?,?,?,?)
            ON CONFLICT(session_id,kind,item_id) DO UPDATE SET data=excluded.data""",
                        (self.session_id, kind, key, json.dumps(data, ensure_ascii=False)))

    def _log(self, event: str, data: dict, key: str) -> None:
        self.db.execute("""INSERT INTO permission_events
            (session_id,at,event,task_id,capability,item_id) VALUES (?,?,?,?,?,?)""",
                        (self.session_id, self._now(), event, data["task_id"], data.get("capability"), key))

    def history(self) -> list[dict]:
        rows = self.db.execute("""SELECT seq,at,event,task_id,capability,item_id FROM permission_events
            WHERE session_id=? ORDER BY seq""", (self.session_id,))
        return [dict(zip(("seq", "at", "event", "task_id", "capability", "item_id"), row)) for row in rows]

    def _task(self, task_id: str, version: int | None = None) -> dict:
        task = self._read("task", task_id)
        _require(bool(task) and not task["closed"] and self._now() < task["expires_at"], "INACTIVE_TASK")
        if version is not None:
            _require(type(version) is int and version == task["version"], "STALE_VERSION")
        return task

    def advance_version(self, version: int) -> None:
        """宿主在用户条件更新的同一事务中调用，旧事件不能借新对象恢复权限。"""
        owner = self._read("owner", "user")
        _require(type(version) is int and version >= owner.get("version", 1), "STALE_VERSION")
        for task in self._rows("task"):
            if task["version"] < version and not task["closed"]:
                self.close_task(task["task_id"])
        self._save("owner", "user", dict(owner, version=version))

    def register(self, role: str, task_id: str, version: int, capabilities: Names, *,
                 objects: Names = (), fields: Names = (), initial: Names = (), delegable: Names = (),
                 requestable: Names | None = None, purpose: str = "", expires_at: datetime | None = None,
                 uses: int = 100) -> dict:
        """宿主用系统和用户委托的交集初始化任务。delegable 不授予自身使用权。"""
        return self._register(None, role, task_id, version, capabilities, objects, fields, initial,
                              delegable, requestable, purpose, expires_at, uses)

    def delegate(self, parent_task_id: str, role: str, task_id: str, version: int, capabilities: Names, *,
                 objects: Names = (), fields: Names = (), initial: Names = (), purpose: str = "",
                 requestable: Names | None = None, expires_at: datetime | None = None,
                 uses: int | None = None) -> dict:
        """capabilities 是宿主选择的接收方策略上限，initial 另受委派权约束。"""
        parent = self._task(parent_task_id, version)
        _require(parent["role"] == "Coordinator" and role in {"Scout", "Analyst"}, "NOT_DELEGABLE")
        return self._register(parent, role, task_id, version, capabilities, objects, fields, initial, (),
                              requestable, purpose, expires_at, parent["uses"] if uses is None else uses)

    def _register(self, parent, role, task_id, version, capabilities, objects, fields, initial,
                  delegable, requestable, purpose, expires_at, uses) -> dict:
        role = Role(role).value
        caps, initial, delegable = _names(capabilities), _names(initial), _names(delegable)
        requestable = caps if requestable is None else _names(requestable)
        objects, fields = _names(objects), _names(fields)
        _require(type(uses) is int and uses > 0 and type(version) is int and version > 0, "INVALID_LIMIT")
        _require(version >= self._read("owner", "user").get("version", 1), "STALE_VERSION")
        _require(set(initial + requestable).issubset(caps), "POLICY_DENIED")
        _require(not delegable or role == "Coordinator", "NOT_DELEGABLE")
        _require("review_permission" not in caps or role == "Auditor", "INDEPENDENT_REVIEW_ONLY")
        now = self._now()
        deadline = _time(expires_at) if expires_at else (parent["expires_at"] if parent else now + 3600)
        _require(deadline > now, "EXPIRED")
        if parent:
            _require(set(initial).issubset(parent["delegable"]) and _within(parent, objects, fields)
                     and uses <= parent["uses"] and deadline <= parent["expires_at"], "NOT_DELEGABLE")
        task = dict(task_id=_text(task_id), role=role, version=version, capabilities=caps, initial=initial,
                    requestable=requestable, objects=objects, fields=fields, delegable=delegable,
                    purpose=purpose, uses=uses, expires_at=deadline, closed=False,
                    parent_task_id=parent["task_id"] if parent else None)
        previous = self._read("task", task_id)
        if previous:
            if not expires_at:
                task["expires_at"] = previous["expires_at"]
            _require(task == previous, "TASK_CONFLICT")
            return self._task(task_id, version)
        if parent:
            for cap in initial:
                _require(not self._blocked(version, cap, objects, fields, delegation=True),
                         "SEPARATE_APPROVAL_REQUIRED")
        self._save("task", task_id, task)
        self._log("DELEGATED" if parent else "REGISTERED", task, task_id)
        for cap in initial:
            self._issue(task, cap, task, "delegated" if parent else "host")
        return task

    def _issue(self, task: dict, capability: str, scope: dict, source: str) -> str:
        grant_id = uuid4().hex
        grant = dict(grant_id=grant_id, source=source, request_id=scope.get("request_id"),
                     task_id=task["task_id"], role=task["role"], version=task["version"],
                     capability=capability, purpose=task["purpose"], objects=scope["objects"],
                     fields=scope["fields"], remaining=scope["uses"], uses=scope["uses"],
                     expires_at=scope["expires_at"], revoked=False, delegable=False)
        self._save("grant", grant_id, grant)
        self._log("GRANTED", grant, grant_id)
        return grant_id

    def list_capabilities(self, task_id: str) -> list[str]:
        return self._task(task_id)["capabilities"]

    def policy(self, task_id: str) -> dict:
        return self._task(task_id)

    def list_permissions(self, task_id: str) -> list[dict]:
        self._task(task_id)
        now = self._now()
        return [g for g in self._rows("grant") if g["task_id"] == task_id and not g["revoked"]
                and g["remaining"] > 0 and now < g["expires_at"]]

    def _grant(self, task_id: str, cap: str, objects: Names, fields: Names) -> dict | None:
        return next((g for g in self.list_permissions(task_id)
                     if g["capability"] == cap and _within(g, objects, fields)), None)

    def allowed(self, task_id: str, capability: str, *, objects: Names = (), fields: Names = (),
                version: int | None = None) -> bool:
        try:
            self._task(task_id, version)
            return self._grant(task_id, capability, _names(objects), _names(fields)) is not None
        except PermissionError:
            return False

    def consume(self, task_id: str, capability: str, call_id: str, *, objects: Names = (),
                fields: Names = (), version: int | None = None) -> bool:
        """执行前预留一次。完全相同的重发返回 False，不再调用处理函数。"""
        task = self._task(task_id, version)
        call = dict(task_id=task_id, capability=capability, objects=_names(objects), fields=_names(fields),
                    version=task["version"])
        key = json.dumps([task_id, _text(call_id)])
        old = self._read("call", key)
        if old:
            _require(old["call"] == call, "CALL_CONFLICT")
            return False
        grant = self._grant(task_id, capability, call["objects"], call["fields"])
        _require(grant is not None, "PERMISSION_REQUIRED")
        grant["remaining"] -= 1
        self._save("grant", grant["grant_id"], grant)
        self._save("call", key, dict(call=call, grant_id=grant["grant_id"]))
        self._log("CONSUMED", grant, call_id)
        return True

    def check_result(self, task_id: str, call_id: str, *, version: int) -> None:
        """提交前核对原授权。最后一次调用已经占用了额度，不能按剩余次数误拒回包。"""
        self._task(task_id, version)
        record = self._read("call", json.dumps([task_id, call_id]))
        _require(bool(record), "UNKNOWN_CALL")
        grant = self._read("grant", record["grant_id"])
        _require(not grant["revoked"] and self._now() < grant["expires_at"], "STALE_GRANT")

    def _blocked(self, version: int, cap: str, objects: Names, fields: Names, *,
                 delegation: bool = False) -> bool:
        # 跨任务按能力与对象判断。改写目标、拆单或另建任务不能绕过待审、单次授权和撤回。
        def overlap(a, b):
            return not a or not b or not set(a).isdisjoint(b)

        def matches(row):
            return (row["version"] == version and row["capability"] == cap
                    and overlap(row["objects"], objects) and overlap(row["fields"], fields))

        if any(g["revoked"] and matches(g) for g in self._rows("grant")):
            return True
        return any((delegation or r["status"] in {"DENIED", "REVOKED"}) and
                   matches(dict(r["original"], version=r["version"])) for r in self._rows("request"))

    def _store_request(self, row: dict, status: str) -> dict:
        row["status"] = status
        self._save("request", row["request_id"], row)
        self._log(status, row, row["request_id"])
        return row

    def request(self, task_id: str, capability: str, reason: str, *, objects: Names = (),
                fields: Names = (), uses: int = 1, request_id: str | None = None,
                expires_at: datetime | None = None) -> dict:
        task = self._task(task_id)
        objects, fields = _names(objects), _names(fields)
        _require(capability in task["requestable"] and _within(task, objects, fields), "POLICY_DENIED")
        _require(type(uses) is int and 0 < uses <= task["uses"], "INVALID_LIMIT")
        _text(reason)
        now = self._now()
        deadline = min(task["expires_at"], _time(expires_at) if expires_at else now + 300)
        _require(deadline > now, "EXPIRED")
        self.sweep()
        original = dict(task_id=task_id, capability=capability, objects=objects, fields=fields, uses=uses)
        if request_id is not None:
            old = self._read("request", request_id)
            if old:
                _require(old["original"] == original, "REQUEST_CONFLICT")
                return old
        grant = self._grant(task_id, capability, objects, fields)
        if grant and grant["remaining"] >= uses:
            return dict(**original, request_id=None, status="ALREADY_GRANTED", grant_id=grant["grant_id"])
        for old in self._rows("request"):
            if old["original"] == original and old["status"] in _PENDING | {"DENIED", "REVOKED"}:
                return old
        _require(not self._blocked(task["version"], capability, objects, fields), "PREVIOUSLY_DENIED")
        manual = task["role"] == "Auditor"
        row = dict(**original, original=original, request_id=request_id or uuid4().hex,
                   role=task["role"], version=task["version"], reason=reason, review_reason=None,
                   manual_review=manual, expires_at=deadline, grant_id=None, scope_id=uuid4().hex,
                   round=1)
        return self._store_request(row, "PENDING_USER" if manual else "PENDING_REVIEW")

    def get(self, request_id: str, *, task_id: str | None = None) -> dict:
        row = self._read("request", request_id)
        _require(bool(row) and (task_id is None or task_id == row["task_id"]), "UNKNOWN_REQUEST")
        if row["status"] in _PENDING and self._now() >= row["expires_at"]:
            return self._store_request(row, "EXPIRED")
        return row

    def sweep(self) -> list[dict]:
        now = self._now()
        return [self._store_request(r, "EXPIRED") for r in self._rows("request")
                if r["status"] in _PENDING and now >= r["expires_at"]]

    def pending(self) -> list[dict]:
        self.sweep()
        return [r for r in self._rows("request") if r["status"] in _PENDING]

    def review(self, request_id: str, reviewer_task_id: str, verdict: str, reason: str, *,
               objects: Names | None = None, fields: Names | None = None,
               uses: int | None = None) -> dict:
        row = self.get(request_id)
        reviewer = self._task(reviewer_task_id, row["version"])
        _require(reviewer["role"] == "Auditor" and not row["manual_review"], "INDEPENDENT_REVIEW_ONLY")
        _require(row["status"] == "PENDING_REVIEW" and verdict in {"APPROVE", "DENY", "MORE"},
                 "INVALID_REVIEW")
        self._task(row["task_id"], row["version"])
        objects = row["objects"] if objects is None else _names(objects)
        fields = row["fields"] if fields is None else _names(fields)
        uses = row["uses"] if uses is None else uses
        _require(_within(row, objects, fields) and type(uses) is int and 0 < uses <= row["uses"]
                 and bool(row["objects"]) == bool(objects) and bool(row["fields"]) == bool(fields),
                 "SCOPE_EXPANSION")
        _text(reason)
        _require(self.consume(reviewer_task_id, "review_permission", f'review/{request_id}/{row["round"]}',
                              objects=row["objects"], version=row["version"]), "DUPLICATE_REVIEW")
        row.update(review_reason=reason, reviewer_task_id=reviewer_task_id)
        if verdict == "APPROVE":
            row.update(objects=objects, fields=fields, uses=uses, scope_id=uuid4().hex)
        return self._store_request(row, {"APPROVE": "PENDING_USER", "DENY": "DENIED",
                                         "MORE": "NEEDS_INFO"}[verdict])

    def supplement(self, request_id: str, task_id: str, reason: str) -> dict:
        row = self.get(request_id, task_id=task_id)
        self._task(task_id, row["version"])
        _require(row["status"] == "NEEDS_INFO", "INVALID_SUPPLEMENT")
        row.update(reason=_text(reason), round=row["round"] + 1)
        return self._store_request(row, "PENDING_REVIEW")

    def decide(self, request_id: str, approved: bool, *, version: int, scope_id: str,
               user_id: str = "local") -> dict:
        """仅认证用户入口可调用。scope_id 绑定用户看到的审批卡，重放不产生第二份授权。"""
        row = self.get(request_id)
        _require(type(approved) is bool and user_id == self.user_id and type(version) is int
                 and version == row["version"] and scope_id == row["scope_id"], "CONSENT_MISMATCH")
        if row.get("decided_by") == user_id and row["status"] == ("APPROVED" if approved else "DENIED"):
            return row
        _require(row["status"] == "PENDING_USER", "NOT_PENDING_USER")
        task = self._task(row["task_id"], version)
        row["decided_by"] = user_id
        if approved:
            _require(not self._blocked(version, row["capability"], row["objects"], row["fields"]),
                     "PREVIOUSLY_DENIED")
            row["grant_id"] = self._issue(task, row["capability"], row, "user")
        return self._store_request(row, "APPROVED" if approved else "DENIED")

    def revoke(self, grant_id: str) -> None:
        """仅宿主响应用户撤回。管家与其他模型均不持有该入口。"""
        grant = self._read("grant", grant_id)
        _require(grant is not None, "UNKNOWN_GRANT")
        if not grant["revoked"]:
            grant["revoked"] = True
            self._save("grant", grant_id, grant)
            self._log("GRANT_REVOKED", grant, grant_id)
            if grant["request_id"]:
                self._store_request(self.get(grant["request_id"]), "REVOKED")

    def close_task(self, task_id: str, *, actor_task_id: str | None = None) -> None:
        """宿主收尾，或仅允许管家取消本人委派的业务任务。"""
        task = self._read("task", task_id)
        _require(bool(task), "UNKNOWN_TASK")
        if actor_task_id is not None:
            actor = self._task(actor_task_id, task["version"])
            _require(actor["role"] == "Coordinator" and task["parent_task_id"] == actor_task_id,
                     "NOT_TASK_OWNER")
        if task["closed"]:
            return
        task["closed"] = True
        self._save("task", task_id, task)
        self._log("CLOSED", task, task_id)
        for row in self.pending():
            if row["task_id"] == task_id:
                self._store_request(row, "REVOKED")
