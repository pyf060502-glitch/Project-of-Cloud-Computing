"""统一工作流。按任务授权并投递事件，同步保存进度、审查结果和可复用证据。"""

import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from rental.adapters.demo import DemoSnapshot
from rental.agents.model import ModelUnavailable
from rental.orchestration.agent_loop import AgentLoop
from rental.orchestration.capabilities import (
    BUSINESS, COMMON, CONTROL, DELEGABLE, LEASE, MANAGER, MODELS, ROLES, SUPERVISOR, arguments,
)
from rental.orchestration.context import constraints_for
from rental.orchestration.intake import merge_requirements, propose_fields, require_inputs, user_text
from rental.orchestration.permissions import PermissionManager
from rental.orchestration.review import ReviewLedger
from rental.orchestration.work_policy import COMMON_PROMPT, PROMPTS, offline_decision
from rental.orchestration.work_tools import RentalTools
from rental.schemas import Constraints
from rental.tools.listings import listing_detail

MANAGER_TASK, AUDIT_TASK = "manager", "independent"
_FIELDS = {"calculate_cost": ["fare", "fees", "budget"], "lookup_commute": ["destination", "fare"],
           "verify_commute": ["destination", "minutes"], "get_listing": ["listing"],
           "audit_lease": ["lease", "fees"], "verify_listings": ["listing"]}
ALL_FIELDS = sorted(set().union(*_FIELDS.values()))
FINAL = {"recommendation", "no_match"}


def _now():
    return datetime.now(timezone.utc)


def _id():
    return uuid4().hex


class Workflow:
    """单进程离线教学会话。所有身份与数据源由应用入口绑定。"""

    def __init__(self, db: sqlite3.Connection, snapshot: DemoSnapshot, *,
                 query: str | None = None, demo: bool = False, focus: str | None = None,
                 withhold_cost: bool = False, session_id: str | None = None,
                 clock=_now, client=None, max_steps: int = 128, user_id: str = "local"):
        self.db, self.clock, self.client, self.source = db, clock, client, snapshot
        self.session_id = session_id or _id()
        if clock().utcoffset() is None:
            raise ValueError("需要带时区的时钟")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS work_sessions (
                        session_id TEXT PRIMARY KEY, data TEXT NOT NULL)""")
            self.pm = PermissionManager(db, self.session_id, clock=clock, user_id=user_id)
            self.ledger = ReviewLedger(db, self.session_id)
            self.loop = AgentLoop(db, self.session_id, context=self._context, decide=self._decide,
                                  execute=self._execute, finish=self._finish, audit_task_id=AUDIT_TASK,
                                  max_steps=max_steps, control_tools=CONTROL, max_turn_steps=16)
            if session_id:
                data = self._load()
                if query is not None:
                    raise ValueError("恢复时不能覆盖用户原话")
                if data["source"] != snapshot.source_version or data["mode"] != self.mode:
                    raise ValueError("恢复时数据版本和决策模式必须一致")
            else:
                if not isinstance(query, str) or not query.strip():
                    raise ValueError("请先说说你的租房需求")
                if focus is not None and focus not in snapshot.listings:
                    raise ValueError("指定房源不存在")
                first = dict(id=_id(), role="user", content=query)
                data = dict(source=snapshot.source_version, started=clock().isoformat(),
                            constraints={}, goal=query, messages=[first], demo=demo,
                            requirements_revision=0, sources={},
                            mode=self.mode, target=1 if focus else None, focus=focus, version=1,
                            memory={}, tasks={}, routes={}, unresolved=[], excluded=[], permissions={},
                            trace=[], business_calls=[], plan=dict(revision=0, steps=[]),
                            questions={}, status="RUNNING", final=None, proposals=[], model_calls=0)
                self._bootstrap(data, withhold_cost)
        if data["focus"]:
            # 在检索工具构造前收窄，不能先读整批房源再隐藏结果。
            k = data["focus"]
            self.source = replace(snapshot, listings={k: snapshot.listings[k]})

    @property
    def mode(self) -> str:
        return "model" if self.client else "offline"

    def _bootstrap(self, data, withhold_cost):
        ids = [data["focus"]] if data["focus"] else list(self.source.listings)
        delegate = DELEGABLE - ({"calculate_cost"} if withhold_cost else set())
        self.pm.register("Coordinator", MANAGER_TASK, 1, MANAGER, initial=MANAGER, objects=ids,
                         fields=ALL_FIELDS, delegable=delegate, purpose="选择满足用户条件的房源")
        self.pm.register("Auditor", AUDIT_TASK, 1, SUPERVISOR, initial=SUPERVISOR - {"get_listing"},
                         objects=ids, fields=ALL_FIELDS, purpose="独立审核业务决策和增权申请")
        self._save(data)
        self.loop.post("Coordinator", MANAGER_TASK, "start", dict(event="goal", **data["messages"][0]))

    def _load(self):
        row = self.db.execute("SELECT data FROM work_sessions WHERE session_id=?", (self.session_id,)).fetchone()
        if row is None:
            raise ValueError("未知会话")
        data = json.loads(row[0])
        # 更新前的归档只含结构化条件，无法还原当时的原文。
        if "messages" not in data:
            data.update(messages=[], goal=None, demo=False, sources={}, requirements_revision=0)
        return data

    def _save(self, data):
        self.db.execute("""INSERT INTO work_sessions VALUES(?,?)
                        ON CONFLICT(session_id) DO UPDATE SET data=excluded.data""",
                        (self.session_id, json.dumps(data, ensure_ascii=False, allow_nan=False)))

    def _business(self, data):
        # 教学快照的日期与本地时钟不同。审批过期仍按真实经过的时间计算。
        origin = max(row.observed_at for row in self.source.listings.values()) + timedelta(minutes=1)
        started = datetime.fromisoformat(data["started"])

        def clock():
            return origin + (self.clock() - started)

        return RentalTools(self.source, self.session_id, Constraints.model_validate(data["constraints"]),
                           data["memory"], clock, origin + timedelta(hours=1))

    def _wake(self, event, **details):
        # 同一批已有管家反馈时，质疑从实时未决列表读取，无需重复唤醒。
        if event in {"challenge", "reviewed"} and any(
                x["task_id"] == MANAGER_TASK and x["status"] == "RUNNABLE" for x in self.loop.pending()):
            return
        self.loop.post("Coordinator", MANAGER_TASK, _id(), dict(event=event, **details))

    def _notify(self, data, request):
        """仅恢复原申请者。回执和收件事件同事务去重。"""
        key, tid = request["request_id"], request["task_id"]
        marker = f"{request['round']}-{request['status']}"
        if data["permissions"].get(key) == marker:
            return
        data["permissions"][key] = marker
        if request["status"] == "PENDING_REVIEW":
            self.loop.post("Auditor", AUDIT_TASK, key + marker, dict(request_id=key), priority=30)
        elif request["status"] != "PENDING_USER" and (
                tid not in data["tasks"] or data["tasks"][tid]["status"] == "ACTIVE"):
            previous = data.get("resume_events", {}).get(key, {})
            if any(t["task_id"] == tid and t["event_id"].startswith(key) and t["status"] == "RUNNABLE"
                   for t in self.loop.pending()):
                # 已排队的恢复事件会读取最新状态，撤回不应再生成第二个恢复轮次。
                return
            event = dict(previous, request_id=key)
            if tid == AUDIT_TASK:
                event = dict(previous, own_request=key)
            self.loop.post(request["role"], tid, key + marker, event, priority=10)

    def _deliver(self, data):
        batch = data.pop("observations", []) + self.ledger.drain()
        if not batch:
            return
        urgent = any(d["level"] == "mandatory" or d["kind"] in {"conflict", "exclusion", "task_failed"}
                     for d in batch)
        # 普通事件在同一批里观察。关键决策及时投递，进入等待时不遗留未送审的摘要。
        if not urgent and len(batch) < 3 and any(t["status"] == "RUNNABLE" for t in self.loop.pending()):
            data["observations"] = batch
            return
        self.loop.post("Auditor", AUDIT_TASK, _id(), dict(reviews=batch), priority=20)

    def _visible(self, data, task_id):
        keys = list(data["memory"].get("rows", {}))
        if data["focus"]:
            keys = [k for k in keys if k == data["focus"]]
        if task_id in data["tasks"]:
            keys = [k for k in keys if k in data["tasks"][task_id]["ids"]]
        return keys

    def _context(self, turn):
        data, tid, role = self._load(), turn["task_id"], turn["role"]
        task = self.pm.policy(tid)
        if role != task["role"] or task["version"] != data["version"]:
            raise ValueError("STALE_TASK")
        grants = self.pm.list_permissions(tid)
        names = {g["capability"] for g in grants}
        visible = self._visible(data, tid)
        independent = tid == AUDIT_TASK
        scope = data["tasks"].get(tid, {})
        payload = turn["payload"]
        context = dict(role=role, independent=independent, goal=task["purpose"], task=scope,
                       version=task["version"], feedback=turn["feedback"], step=turn["step"],
                       constraints=constraints_for("Coordinator" if independent else role,
                                                   Constraints.model_validate(data["constraints"])),
                       tools={n: MODELS[n].model_json_schema() for n in sorted(names)},
                       limits={g["capability"]: {k: g[k] for k in ("remaining", "expires_at")}
                               for g in grants},
                       observations=[], remaining=self.loop.get_status()["remaining"])
        if "list_capabilities" in names:
            context["requestable"] = task["requestable"]
        if "list_permissions" in names:
            context["scopes"] = {g["capability"]: g["objects"] for g in grants if g["source"] == "user"}
        if "list_roles" in names:
            context["roles"] = {k: sorted(v - COMMON) for k, v in ROLES.items()}
        # 审批记录、计划历史、证据分别受控。模型不会接收原始 SQLite 对象或其他人的收件箱。
        for item in turn["observations"]:
            if "error" not in item["result"]:
                try:
                    ref = json.dumps([turn["event_id"], item["id"]])
                    self.pm.check_result(tid, ref, version=data["version"])
                except PermissionError:
                    continue
            context["observations"].append(item)
        if "search_memory" in names:
            permitted = {k for g in grants if g["capability"] == "search_memory" for k in g["objects"]}
            context["facts"] = self._business(data).facts([k for k in visible if k in permitted])
        if "read_plan" in names and data["plan"]["revision"]:
            context["plan"] = data["plan"]
        if tid == MANAGER_TASK:
            context.update(goal=data["goal"] or task["purpose"], messages=data["messages"],
                           requirements_revision=data["requirements_revision"], sources=data["sources"],
                           focus=data["focus"], target=data["target"], delegable=task["delegable"],
                           exhausted=data["memory"].get("exhausted", False), unresolved=data["unresolved"],
                           issues=self.ledger.pending(), event=payload)
            for item in context["issues"]:
                if item["actor"] == "Host" and item["payload"].get("task_id") in data["tasks"]:
                    item["affected_ids"] = self._visible(data, item["payload"]["task_id"])
        if independent:
            context["routes"] = data["routes"] if "verify_commute" in names else {}
            context["reviews"] = []
            if "own_request" in payload:
                req = self.pm.get(payload["own_request"], task_id=tid)
                context["own_request"] = dict(status=req["status"], capability=req["capability"])
            if "inspect_decision" in names:
                for item in payload.get("reviews", []):
                    latest = self.ledger.inspect(item["decision_id"])
                    if latest["version"] == item["version"]:
                        if latest["level"] == "mandatory":
                            context["reviews"].append(latest)
                        else:
                            context["reviews"].append(dict(item, verdict=latest["verdict"]))
        if "request_id" in payload:
            req = self.pm.get(payload["request_id"], task_id=None if independent else tid)
            if req["task_id"] == tid or (independent and "review_permission" in names):
                context["permission"] = {k: req[k] for k in ("request_id", "role", "capability", "status",
                    "reason", "review_reason", "objects", "fields", "uses", "expires_at")}
                context["permission"]["checks"] = data["tasks"].get(req["task_id"], {}).get("checks", [])
        return context

    def _decide(self, turn, context):
        if not self.client:
            return offline_decision(context)
        data = self._load()
        data["model_calls"] += 1
        self._save(data)
        try:
            response = self.client.complete(PROMPTS[turn["role"]] + COMMON_PROMPT, deepcopy(context), 30.0)
            return json.loads(response.content)
        except (ValueError, RecursionError):
            raise ValueError("INVALID_MODEL_JSON") from None
        except (TimeoutError, ModelUnavailable, ConnectionError):
            raise ValueError("MODEL_UNAVAILABLE") from None

    def _delegate(self, data, args, lease=False):
        tid = _id()
        role = "Auditor" if lease else args["role"]
        ids = args["ids"]
        if (role == "Scout") != (not ids) or not set(ids) <= set(self._visible(data, MANAGER_TASK)):
            raise ValueError("LISTING_SCOPE")
        if lease:
            args = dict(role=role, ids=ids, checks=["audit_lease"], goal=args["reason"],
                        done_when="核查书面依据和必付费")
            self.pm.register(role, tid, 1, LEASE, objects=ids, fields=ALL_FIELDS,
                             initial=LEASE - {"get_listing"}, purpose=args["goal"])
        else:
            checks = set(args["checks"])
            if not checks <= BUSINESS[role] or not set(args["grants"]) <= (checks | {"get_listing","search_memory","get_evidence"}):
                raise ValueError("INVALID_DELEGATION")
            if any(set(ids) & set(req["objects"]) for req in self.pm.pending()):
                raise ValueError("PENDING_SCOPE")
            caps = COMMON | checks | {"get_listing", "get_evidence", "search_memory"}
            self.pm.delegate(MANAGER_TASK, role, tid, 1, caps, objects=ids, fields=ALL_FIELDS,
                             initial=COMMON | set(args["grants"]), purpose=args["goal"])
        data["tasks"][tid] = dict(**args, done=[], checked={}, status="ACTIVE")
        self.loop.post(role, tid, _id(), dict(event="task"), priority=5)
        return dict(task_id=tid, _done=True)

    def _rank(self, data):
        require_inputs(data["constraints"], "rank_candidates")
        model = self._business(data)
        rank = model.host.rank()
        allowed = set(self._visible(data, MANAGER_TASK))
        items = [r for r in rank["items"] if r["listing_id"] in allowed - set(data["excluded"])]
        pending = [r["listing_id"] for r in rank["pending"] if r["listing_id"] in allowed]
        return dict(ids=[r["listing_id"] for r in items], pending=pending, items=items)

    def _validate_final(self, data, kind, ids):
        require_inputs(data["constraints"], kind)
        for key in data["excluded"]:
            route = data["routes"].get(key)
            if not route or route["commute_min"] <= data["constraints"]["work"]["commute_limit_min"]:
                raise ValueError("UNSUPPORTED_EXCLUSION")
        if self.pm.pending() or any(t["status"] == "ACTIVE" for t in data["tasks"].values()):
            raise ValueError("PENDING_TASKS")
        if data["unresolved"] or data["questions"]:
            raise ValueError("MISSING_EVIDENCE")
        ranking = self._rank(data)
        if kind == "recommendation":
            if not ids or ids != ranking["ids"][:data["target"]]:
                raise ValueError("RANKING_MISMATCH")
        elif (ids or ranking["pending"] or ranking["ids"] or not data["memory"].get("exhausted")
              or not self._visible(data, MANAGER_TASK)):
            raise ValueError("CANNOT_DECLARE_NO_MATCH")
        return ranking

    def _execute(self, turn, name, raw, call_id):
        data, tid = self._load(), turn["task_id"]
        args = arguments(name, raw)
        ids = args.get("ids", [args["listing_id"]] if "listing_id" in args else [])
        if not set(ids) <= set(self._visible(data, tid)):
            raise ValueError("LISTING_SCOPE")
        policy = self.pm.policy(tid)
        if policy["role"] != turn["role"] or name not in policy["capabilities"]:
            raise ValueError("NOT_A_CAPABILITY")
        key = json.dumps([turn["event_id"], call_id])
        if name != "review_permission":
            if not self.pm.consume(tid, name, key, objects=ids, fields=_FIELDS.get(name, ()),
                                   version=data["version"]):
                raise ValueError("DUPLICATE_CALL")
        output = self._invoke(data, turn, name, args, ids)
        if name != "review_permission":
            self.pm.check_result(tid, key, version=data["version"])
        self._save(data)
        return output

    def _invoke(self, data, turn, name, a, ids):
        tid = turn["task_id"]
        if name == "parse_query":
            text = user_text(data, a["message_id"])
            return dict(message_id=a["message_id"], fields=propose_fields(text))
        if name == "update_requirements":
            if self.pm.pending() or self.ledger.pending():
                raise ValueError("REQUIREMENTS_IN_USE")
            return merge_requirements(data, **a)
        require_inputs(data["constraints"], name)
        if name == "list_permissions":
            return dict(grants=self.pm.list_permissions(tid), delegable=self.pm.policy(tid)["delegable"])
        if name == "list_capabilities":
            return dict(capabilities=self.pm.list_capabilities(tid))
        if name == "list_roles":
            return {k: sorted(v) for k, v in ROLES.items()}
        if name == "list_tasks":
            return dict(tasks=data["tasks"])
        if name == "read_plan":
            return data["plan"]
        if name in {"submit_plan", "update_plan"}:
            if a["revision"] != data["plan"]["revision"]:
                raise ValueError("STALE_PLAN")
            plan = data["plan"] = dict(revision=a["revision"] + 1, steps=a["steps"])
            self.ledger.record(_id(), "plan_changed", plan)
            return plan
        if name == "delegate_task":
            return self._delegate(data, a)
        if name == "cancel_task":
            task_id = a["task_id"]
            if task_id not in data["tasks"] or data["tasks"][task_id]["status"] != "ACTIVE":
                raise ValueError("NOT_CANCELLABLE")
            self.pm.close_task(task_id, actor_task_id=tid)
            self.loop.cancel(data["tasks"][task_id]["role"], task_id)
            data["tasks"][task_id]["status"] = "CANCELLED"
            return dict(cancelled=task_id)
        if name == "ask_user":
            qid = _id()
            data["questions"][qid] = a["question"]
            data["messages"].append(dict(role="assistant", id=qid, content=a["question"]))
            return dict(_wait=True, question_id=qid)
        if name == "request_review" and ids:
            return self._delegate(data, a, lease=True)
        if name in {"request_permission", "review_permission", "supplement_request", "get_permission_status"}:
            return self._permission(data, turn, name, a)
        if name in {"exclude", "reconsider", "verify_commute", "inspect_decision",
                    "check_constraints", "submit_review", "propose", "request_review"}:
            return self._review(data, turn, name, a, ids)
        if name == "rank_candidates":
            return self._rank(data)
        business = self._business(data)
        if name in {"inspect_state", "search_memory"}:
            return business.facts(ids or self._visible(data, tid))
        if name == "get_evidence":
            return business.reference(a["listing_id"], a["ref"])
        if name == "get_listing":
            return listing_detail(self.source.listings[ids[0]], {}, business.host.clock())
        task = data["tasks"][tid]
        if name not in task["checks"] or name in task["done"]:
            raise ValueError("TASK_SCOPE")
        checked = task["checked"].get(name, [])
        if set(ids).intersection(checked):
            raise ValueError("REUSE_EXISTING_RESULT")
        result = business.investigate(name, ids, limit=a.get("limit", 8))
        data["business_calls"].extend(dict(task_id=tid, name=c.name, listing_id=c.args.get("listing_id"))
                                      for c in business.host.calls)
        if name == "verify_listings":
            task["ids"] = result["ids"]
            if data["focus"]:
                task["ids"] = result["ids"] = [k for k in result["ids"] if k == data["focus"]]
        task["checked"][name] = checked + ids
        if name == "verify_listings" or set(task["checked"][name]) == set(task["ids"]):
            task["done"].append(name)
        data["memory"] = business.snapshot()
        if name == "audit_lease" and any(r.fees for k, r in business.host.reviews.items() if k in ids):
            self.ledger.record(_id(), "fee_changed", dict(task_id=tid), actor="Host",
                               evidence_refs=result["evidence_refs"])
        return result

    def _permission(self, data, turn, name, a):
        tid = turn["task_id"]
        if name == "get_permission_status":
            return self.pm.get(a["request_id"], task_id=tid)
        if name == "review_permission":
            if tid != AUDIT_TASK or turn["payload"].get("request_id") != a["request_id"]:
                raise ValueError("INDEPENDENT_REVIEW_ONLY")
            req = self.pm.review(reviewer_task_id=tid, **a)
            self._notify(data, req)
            return dict(_done=True, status=req["status"])
        if name == "supplement_request":
            req = self.pm.supplement(task_id=tid, **a)
        else:
            pre_search = turn["role"] == "Scout" and a["capability"] == "verify_listings"
            if (not a["objects"] and not pre_search) or not set(a["objects"]) <= set(self._visible(data, tid)):
                raise ValueError("REQUEST_SCOPE")
            req = self.pm.request(tid, fields=_FIELDS.get(a["capability"], ()), **a)
        if req["status"] not in {"PENDING_REVIEW", "PENDING_USER"}:
            return dict(status=req["status"])
        data.setdefault("resume_events", {}).setdefault(req["request_id"], turn["payload"])
        self._notify(data, req)
        return dict(_wait=True, request_id=req["request_id"], status=req["status"])

    def _review(self, data, turn, name, a, ids):
        if name in {"request_review", "propose"}:
            kind = a.get("kind", "request_review")
            if kind in FINAL:
                if self.ledger.pending():
                    raise ValueError("REVIEW_REQUIRED")
                self._validate_final(data, kind, ids)
            scope = self._visible(data, MANAGER_TASK) if kind == "no_match" else ids
            _, refs = self._business(data).host.memory.decision_inputs(scope, 1)
            d = self.ledger.record(_id(), kind, dict(**a, constraint_version=data["version"],
                                                   requirements_revision=data["requirements_revision"],
                                                   revision=data["memory"].get("revision", 0)),
                                   evidence_refs=refs)
            return dict(_done=True, decision_id=d["decision_id"])
        if name == "exclude":
            if ids[0] in data["excluded"]:
                raise ValueError("ALREADY_EXCLUDED")
            data["excluded"].append(ids[0])
            self.ledger.record(_id(), "exclusion", dict(**a, constraint_version=1,
                               commute_limit_min=data["constraints"]["work"]["commute_limit_min"]))
            return dict(_done=True)
        if name == "verify_commute":
            route = self._business(data).verify_commute(ids[0])
            data["routes"][ids[0]] = route
            return route
        d = self.ledger.inspect(a["decision_id"])
        key = d["payload"].get("listing_id")
        route = data["routes"].get(key)
        if name == "reconsider":
            if d["kind"] != "exclusion":
                observation = d["actor"] == "Host" and d["kind"] in {"fee_changed","task_complete","task_failed"}
                if (not observation and d["actor"] != "Coordinator") or d["verdict"] not in {"BLOCK", "REVIEW"}:
                    raise ValueError("NO_OPEN_CHALLENGE")
                payload = d["payload"]
                if d["kind"] in FINAL:
                    self._validate_final(data, d["kind"], payload["ids"])
                visible = payload.get("ids") or self._visible(data, MANAGER_TASK)
                if observation:
                    visible = self._visible(data, payload["task_id"])
                _, refs = self._business(data).host.memory.decision_inputs(visible, 1)
                if not set(a["evidence_refs"]) <= set(refs) or not set(a["evidence_refs"]) - set(d["evidence_refs"]):
                    raise ValueError("EVIDENCE_SCOPE")
                self.ledger.record(d["decision_id"], d["kind"],
                                   dict(payload, revision=data["memory"]["revision"]),
                                   version=d["version"] + 1, evidence_refs=refs, actor=d["actor"])
                return dict(_done=True)
            if (d["kind"] != "exclusion" or key not in data["excluded"] or not route
                    or d["verdict"] not in {"REVIEW", "BLOCK"} or a["evidence_refs"] != [route["ref"]]):
                raise ValueError("NEW_EVIDENCE_REQUIRED")
            data["excluded"].remove(key)
            self.ledger.record(d["decision_id"], "exclusion", dict(d["payload"], reconsidered=True),
                               version=d["version"] + 1, evidence_refs=a["evidence_refs"])
            return dict(_done=True)
        if not any(item["decision_id"] == d["decision_id"] and item["version"] == d["version"]
                   for item in turn["payload"].get("reviews", [])):
            raise ValueError("DECISION_SCOPE")
        if name == "inspect_decision":
            return d
        check = self.ledger.check_constraints(d["decision_id"], route)
        if name == "check_constraints":
            return check
        if a["verdict"] in {"PASS", "WARNING"} and check["suggested_verdict"] in {"REVIEW", "BLOCK"}:
            raise ValueError("CONSTRAINT_CONFLICT")
        if d["kind"] in FINAL and a["verdict"] in {"PASS", "WARNING"}:
            if not a["evidence_refs"]:
                raise ValueError("MISSING_REVIEW_EVIDENCE")
            self._validate_final(data, d["kind"], d["payload"]["ids"])
        if d["kind"] == "exclusion" and route and route["ref"] not in a["evidence_refs"]:
            raise ValueError("MISSING_ROUTE_REFERENCE")
        vote = self.ledger.submit(**a, allowed_refs=[route["ref"]] if route else [])
        if d["verdict"] != "PENDING":
            return dict(verdict=vote["verdict"])
        if vote["verdict"] in {"REVIEW", "BLOCK"}:
            self._wake("challenge", decision_id=d["decision_id"])
        elif d["kind"] in FINAL:
            data["final"] = d["decision_id"]
        elif d["kind"] in {"external", "visit", "relax"}:
            # 审核通过也只能生成草案，当前宿主没有外部执行器。
            data["proposals"].append(dict(decision_id=d["decision_id"], kind=d["kind"], executed=False))
            self._wake("proposal_reviewed", kind=d["kind"])
        elif d["level"] == "mandatory" or d["kind"] == "exclusion":
            self._wake("reviewed", decision_id=d["decision_id"])
        return dict(verdict=vote["verdict"])

    def _finish(self, turn, result):
        data, tid = self._load(), turn["task_id"]
        status = result.get("status")
        if status not in ("COMPLETE", "PARTIAL") or set(result) != {"status"}:
            raise ValueError("RESULT_STATUS_ONLY")
        if tid == AUDIT_TASK:
            for item in turn["payload"].get("reviews", []):
                if item["level"] == "mandatory" or item["kind"] == "exclusion":
                    if self.ledger.inspect(item["decision_id"])["verdict"] == "PENDING":
                        raise ValueError("REVIEW_REQUIRED")
            request_id = turn["payload"].get("request_id")
            if request_id and self.pm.get(request_id)["status"] == "PENDING_REVIEW":
                raise ValueError("PERMISSION_REVIEW_REQUIRED")
            return
        if tid == MANAGER_TASK:
            if status == "COMPLETE":
                raise ValueError("PROPOSE_FOR_REVIEW")
            if self.ledger.pending() or self.pm.pending() or any(
                    t["status"] == "ACTIVE" for t in data["tasks"].values()):
                raise ValueError("PENDING_REVIEW_OR_TASK")
            data["partial_requested"] = True
        else:
            task = data["tasks"][tid]
            if status == "COMPLETE" and set(task["checks"]) != set(task["done"]):
                raise ValueError("CHECKS_INCOMPLETE")
            if status == "PARTIAL":
                data["unresolved"].extend(task["ids"])
            task["status"] = status
            self.pm.close_task(tid)
            _, refs = self._business(data).host.memory.decision_inputs(self._visible(data, tid), 1)
            self.ledger.record(_id(), "task_complete" if status == "COMPLETE" else "task_failed",
                                dict(task_id=tid, status=status, action=task["role"]), actor="Host",
                                evidence_refs=refs)
            self._wake("task_result", task_id=tid, status=status)
        self._save(data)

    def _sync(self, data):
        self.pm.sweep()
        for rid in list(data["permissions"]):
            self._notify(data, self.pm.get(rid))

    def _seal(self, data):
        if self.ledger.pending() or self.pm.pending() or self.loop.pending() or data.get("observations"):
            return
        if data.get("partial_requested") and not data["final"]:
            data["status"] = "PARTIAL"
            self.pm.close_task(MANAGER_TASK)
            self.pm.close_task(AUDIT_TASK)
            return
        if not data["final"]:
            return
        d = self.ledger.inspect(data["final"])
        if (d["verdict"] not in {"PASS", "WARNING"} or d["payload"]["revision"] != data["memory"]["revision"]
                or d["payload"].get("requirements_revision", 0) != data["requirements_revision"]):
            return
        ranked = self._validate_final(data, d["kind"], d["payload"]["ids"])
        data["recommendations"] = ranked["items"][:data["target"]]
        enough = bool(data["recommendations"]) if data["target"] is None else len(data["recommendations"]) == data["target"]
        data["status"] = "COMPLETE" if enough else "PARTIAL"
        self.pm.close_task(MANAGER_TASK)
        self.pm.close_task(AUDIT_TASK)

    def step(self) -> dict | None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            data = self._load()
            if data["status"] != "RUNNING":
                return None
            if self.clock() >= datetime.fromisoformat(data["started"]) + timedelta(hours=1):
                self.pm.advance_version(data["version"] + 1)
                data["status"] = "EXPIRED"
                self._save(data)
                return None
            self._sync(data)
            self._save(data)
            trace = self.loop.step()
            data = self._load()
            self._deliver(data)
            if trace:
                data["trace"].append(trace)
            self._seal(data)
            self._save(data)
            return trace

    def run(self) -> dict:
        while self.step() is not None:
            pass
        return self.report()

    def decide_permission(self, request_id: str, approved: bool, *, version: int, scope_id: str) -> dict:
        """本地用户入口，必须传回所见卡片的版本与范围号。"""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            data = self._load()
            req = self.pm.decide(request_id, approved, version=version, scope_id=scope_id,
                                 user_id=self.pm.user_id)
            self._notify(data, req)
            self._save(data)
            return req

    def answer(self, question_id: str, answer: str) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            data = self._load()
            if not answer.strip() or question_id not in data["questions"] or data["status"] != "RUNNING":
                raise ValueError("QUESTION_REQUIRED")
            data["questions"].pop(question_id)
            message = dict(id=_id(), role="user", content=answer, question_id=question_id)
            data["messages"].append(message)
            self._wake("answer", **message)
            self._save(data)

    def revoke(self, grant_id: str) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            data = self._load()
            self.pm.revoke(grant_id)
            self._sync(data)
            self._save(data)

    def report(self) -> dict:
        data = self._load()
        with self.db:
            pending = self.pm.pending()
        issues, work = self.ledger.pending(), self.loop.pending()
        status = data["status"]
        if status == "RUNNING" and not any(t["status"] == "RUNNABLE" for t in work):
            status = "WAITING" if pending or data["questions"] else "BLOCKED"
        facts = self._business(data).facts(self._visible(data, MANAGER_TASK))
        limitations = []
        if facts:
            limitations.append("通勤数据只覆盖工作日早高峰，未核验加班后的返程、末班车和居住舒适度。")
        return dict(session_id=self.session_id, mode=self.mode, status=status,
                    goal=data["goal"], messages=data["messages"], constraints=data["constraints"],
                    requirements_revision=data["requirements_revision"], sources=data["sources"],
                    demo=data["demo"], target=data["target"], limitations=limitations,
                    trace=data["trace"], plan=data["plan"], tasks=data["tasks"], facts=facts,
                    business_calls=data["business_calls"], budget=self.loop.get_status(),
                    reviews=self.ledger.history(), pending_reviews=issues, inbox=work,
                    permissions=pending, questions=data["questions"], proposals=data["proposals"],
                    recommendations=data.get("recommendations", []), excluded=data["excluded"],
                    routes=data["routes"], model_calls=data["model_calls"])
