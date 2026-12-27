"""Offline contract checks for the published examples, not a rental application."""
import json
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PROTOCOL = ROOT / "05-通信协议"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def check(condition, why):
    if not condition:
        raise ValueError(why)


def validator(filename):
    schema = read(PROTOCOL / filename)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


MESSAGE = validator("protocol.schema.json")
TOOL = validator("tools.schema.json")


def validate_part(validator, name, example):
    partial = {"$defs": validator.schema["$defs"], "$ref": "#/$defs/" + name}
    validator.evolve(schema=partial).validate(example)


def check_markdown():
    """Check the public JSON fragments against the same contracts as messages."""
    expected = {
        "01": ["CoordinatorOutput"],
        "02": ["find_stops", "search_listings", "ScoutOutput"],
        "03": ["AnalystInput", ["search_poi", "route", "check_trip"],
               "AnalystResult", "calculate_cost"],
        "04": ["AuditorInput", "read_clauses", "Fee[]", "draft_inquiry"],
    }
    count = 0
    for prefix, parts in expected.items():
        path, = ROOT.glob(prefix + "-*/README.md")
        blocks = re.findall(r"```json\n(.*?)\n```", path.read_text(encoding="utf-8"), re.S)
        check(len(blocks) == len(parts), f"check example list for {path}")
        for part, block in zip(parts, blocks):
            value = json.loads(block)
            if part == "Fee[]":
                check(len(value) == 2, "expected two fees")
                for fee in value:
                    validate_part(MESSAGE, "Fee", fee)
            elif isinstance(part, list):
                check(len(value) == len(part), "unexpected tool sequence")
                for name, args in zip(part, value):
                    validate_part(TOOL, name, args)
            else:
                validate_part(MESSAGE if part[0].isupper() else TOOL, part, value)
            count += 1
    return count


def evidence_refs(value):
    if isinstance(value, dict):
        yield from value.get("evidence_refs", [])
        for child in value.values():
            yield from evidence_refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from evidence_refs(child)


def stream(rows):
    """Each fixture is a complete, ordered, single-session log of one version."""
    seen, tasks, completed = {}, {}, set()
    for seq, row in enumerate(rows, 1):
        MESSAGE.validate(row)
        tid, mid, parent = row["task_id"], row["message_id"], row["reply_to"]
        check(row["session_id"] == rows[0]["session_id"], "mixed sessions")
        check(row["seq"] == seq and mid not in seen, "sequence or duplicate message")
        check(parent is None or parent in seen, "unknown or future parent")
        check(row["constraint_version"] == 1, "unexpected constraint version")
        if row["type"] == "TASK":
            check(tid not in tasks, "duplicate task")
            tasks[tid] = row
        elif row["type"] == "RESULT":
            check(tid in tasks and tid not in completed, "unknown or repeated result")
            task = tasks[tid]
            check(parent == task["message_id"] and row["sender"] == task["recipient"],
                  "wrong reply or role")
            completed.add(tid)
        seen[mid] = row
        yield row, tasks.get(tid)
    check(set(tasks) == completed, "unanswered task")


def amounts(records, fees):
    home = records["E-H03-L"]["value"]
    route = records["E-H03-T"]["value"]
    work = records["E-USER"]["value"]["work"]
    rent = home["rent_fen"]
    monthly = rent + home["utilities_fen"] + 2 * work["days_per_month"] * route["fare_fen"]
    upfront = rent * (home["deposit_months"] + home["prepay_months"]) + home["broker_fen"]
    for fee in fees.values():
        value = fee["amount_fen"]
        if value is None:
            value = (rent * fee["rate_bps"] + 5000) // 10000
        if fee["period"] == "MONTHLY":
            monthly += value
        if fee["due_at_signing"]:
            upfront += value
    return monthly, upfront


def validate_h03(case):
    records = {e["evidence_id"]: e for e in case["records"]}
    check(len(records) == len(case["records"]), "duplicate evidence")
    claims, fees, pending = {}, {}, []
    totals = []
    call, response = case["tool_example"]
    TOOL.validate(call)
    TOOL.validate(response)
    check(call["call_id"] == response["call_id"] and response["status"] == "OK", "tool pair")
    used_call = False
    for row, task in stream(case["messages"]):
        p = row["payload"]
        for ref in evidence_refs(p):
            check(ref in records and records[ref]["visible_from_seq"] <= row["seq"],
                  f"unknown or premature evidence {ref}")
            check(records[ref]["listing_id"] in (None, "H03"), "wrong evidence subject")
        if row["type"] == "TASK":
            if row["recipient"] != "Coordinator":
                proposal = {k: p[k] for k in ("goal", "input")}
                proposal["role"] = row["recipient"]
                check(proposal in pending, "unproposed task")
                pending.remove(proposal)
            continue
        if row["type"] == "EVENT":
            if p["event"] == "INVALIDATED":
                check(p["cause_id"] in claims and p["claim_id"] in claims, "unknown claim")
                claims[p["claim_id"]] = "INVALIDATED"
            else:
                check(p["event"] == "CLAIM_ACCEPTED" and p["listing_id"] == "H03", "unexpected event")
                check(p["claim_id"] not in claims, "duplicate claim")
                check(all(claims.get(c) == "VERIFIED" for c in p["depends_on"]), "invalid dependency")
                if p["replaces"]:
                    check(claims.get(p["replaces"]) == "INVALIDATED", "old claim still active")
                claims[p["claim_id"]] = p["state"]
            continue
        output, role = p["output"], row["sender"]
        check(output is not None, "missing successful result")
        original = task["payload"]["input"]
        if role == "Coordinator":
            check(output["action"] in original["allowed_actions"], "disallowed action")
            pending.extend(output.get("assignments", []))
        elif role == "Scout":
            check([c["listing_id"] for c in output["candidates"]] == ["H03"], "wrong candidate")
        elif role == "Auditor":
            review, = output["reviews"]
            check(review["verdict"] == "CLEAR" and review["listing_id"] == "H03", "risk mismatch")
            check(p["request"] and p["request"]["target_claim_id"] == "CL-03", "missing challenge")
            for fee in review["fees"]:
                check(fee["fee_id"] not in fees, "duplicate fee")
                fees[fee["fee_id"]] = fee
        elif role == "Analyst":
            assessment, = output["assessments"]
            check(assessment["listing_id"] == "H03", "wrong cost subject")
            check(set(original["fee_refs"]) == set(fees), "stale fee set")
            check(assessment["basis"] == ("REVIEWED" if fees else "PROVISIONAL"), "invalid basis")
            pair = amounts(records, fees)
            check(pair == (assessment["monthly_fen"], assessment["upfront_fen"]), "incorrect amount")
            totals.append(pair)
            if fees:
                check(original["checks"] == ["COST"], "unnecessary trip recomputation")
                check(call["task_id"] == row["task_id"] and call["role"] == role and
                      call["session_id"] == row["session_id"] and
                      call["constraint_version"] == row["constraint_version"], "tool caller")
                check(call["args"]["fee_refs"] == original["fee_refs"], "tool fees")
                data = response["data"]
                check(pair == (data["monthly_fen"], data["upfront_fen"]), "tool result")
                used_call = True
    check(used_call and not pending, "incomplete demonstration")
    check(totals == [(311200, 580000), (346400, 615200)], "unexpected H03 fixture")
    check(claims.get("CL-03") == "INVALIDATED" and claims.get("CL-05") == "REJECTED",
          "incorrect final claim")
    check(case["messages"][-1]["payload"]["output"].get("outcome") == "NO_MATCH", "not stopped")


def validate_booking(rows):
    current, expiry = None, None
    confirmed, booked, requests = set(), {}, {}
    for row, _ in stream(rows):
        p = row["payload"]
        k = (p["plan_id"], p["plan_version"])
        if p["event"] == "PLAN_READY":
            check(not any(s == "UNKNOWN" for _, s in requests.values()), "unresolved request")
            check(current is None or k[1] > current[1], "stale plan")
            current, stops = k, set(p["listing_ids"])
            expiry = datetime.fromisoformat(p["expires_at"])
            check(set(booked) <= stops, "lost booked stop")
        elif p["event"] == "USER_CONFIRMED":
            check(k == current and datetime.fromisoformat(row["at"]) < expiry, "expired confirmation")
            confirmed.add(k)
        else:
            check(p["event"] == "RECEIPT" and k == current and k in confirmed, "unconfirmed")
            lid, rid, status = p["listing_id"], p["request_id"], p["state"]
            check(lid in stops and lid not in booked, "unexpected or repeated stop")
            check(rid not in requests or requests[rid] == (lid, "UNKNOWN"), "request reuse")
            requests[rid] = (lid, status)
            if status == "BOOKED":
                booked[lid] = rid
    check(booked == {"H07": "REQ-H07", "H08": "REQ-H08"}, "wrong outcome")


def reject(validate, sample, mutate, label):
    changed = deepcopy(sample)
    mutate(changed)
    try:
        validate(changed)
    except (ValidationError, ValueError):
        return
    raise AssertionError("accepted invalid case: " + label)


def check_tool_matrix():
    examples = read(HERE / "tool-inputs.json")
    roles = {"Coordinator", "Scout", "Analyst", "Auditor"}
    declared = TOOL.schema["$defs"]["Call"]["properties"]["name"]["enum"]
    check(len(examples) == len(set(declared)) == 24, "unexpected tool count")
    check({e["name"] for e in examples} == set(declared), "incomplete tool examples")
    accepted = 0
    for item in examples:
        check(set(item["allowed_roles"]) <= roles, "unrecognized role")
        for role in roles:
            call = dict(session_id="acl", task_id="T", call_id="K", constraint_version=1,
                        name=item["name"], role=role, args=item["args"])
            expected = role in item["allowed_roles"]
            check(TOOL.is_valid(call) == expected, f"{role} / {item['name']}")
            accepted += int(expected)
    return accepted, len(examples) * len(roles) - accepted


def main():
    case, booking = read(HERE / "h03.json"), read(HERE / "booking.json")
    blocks = check_markdown()
    allowed, denied = check_tool_matrix()
    validate_h03(case)
    validate_booking(booking)
    invalid = [
        (lambda x: x["messages"][8].update(reply_to="M3"), "reply to wrong task"),
        (lambda x: x["messages"][8].update(constraint_version=2), "wrong version"),
        (lambda x: x["messages"][8]["payload"].update(evidence_refs=["E-404"]), "invented citation"),
        (lambda x: x["messages"][8]["payload"].update(evidence_refs=["E-COST-1"]), "future evidence"),
        (lambda x: x["records"][2].update(listing_id="H02"), "another listing"),
        (lambda x: x["messages"][19]["payload"]["output"]["assessments"][0].update(monthly_fen=311200), "stale total"),
        (lambda x: x["messages"][13]["payload"]["output"]["reviews"][0]["fees"][0].update(amount_fen=0), "ambiguous fee"),
        (lambda x: x["tool_example"][0].update(role="Scout"), "wrong tool role"),
        (lambda x: x["tool_example"][0].update(name="book"), "direct booking"),
    ]
    for mutate, label in invalid:
        reject(validate_h03, case, mutate, label)
    reject(validate_booking, booking, lambda x: x[4]["payload"].update(state="UNKNOWN"), "replan too early")
    reject(validate_booking, booking, lambda x: x[6]["payload"].update(plan_version=1), "confirm old plan")
    reject(validate_booking, booking, lambda x: x[7]["payload"].update(listing_id="H07"), "duplicate booking")
    print(f"PASS: {blocks} Markdown fragments, {len(case['messages']) + len(booking)} messages, "
          f"1 tool pair, {len(invalid) + 3} negative cases. "
          f"Role/tool matrix: {allowed} allowed, {denied} denied.")


if __name__ == "__main__":
    main()
