"""Assignments, current device evidence and per-goal learning records."""
from collections import Counter
from datetime import datetime, timezone
import json
import os
import re
import secrets

from .connectivity import parse_ping_records
from .experiment_goals import check_goals, validate_goal_fields
from .network_map import build_map
from .observation_text import observation_state, safe_text
from .operation_history import inspect_history
from .personal import SignInError

PRACTICE = "practice"
CONFIG = "display current-configuration"
INTERFACES = "display ip interface brief"
OSPF_INTERFACES = "display ospf interface"
PEERS = "display ospf peer"
ROUTES = "display ip routing-table"
PING_PREFIX = "ping -c 5 "
GUIDANCE = {
    "reachability": ("检查目标地址与收发统计。", "从实验要求指定的设备发起验证，记录 sent 和 received。"),
    "route_protocol": ("查看目标网段的路由来源。", "对照路由表的 Destination/Mask 和 Proto 列，确认选中的路由协议。"),
    "ospf_neighbor": ("查看邻居表中的 Router ID 与 State。", "对照两端的互联接口和 OSPF 区域，确认邻居标识与状态。"),
    "ospf_interface_area": ("先比较同一互联链路两端的区域。", "对照 display ip interface brief 和 display ospf interface，按接口地址匹配 Area。"),
    "config_absent": ("检查当前配置里是否仍有该类命令。", "对照实验要求与配置中的同类命令，检查临时配置是否仍然生效。"),
    "config_contains": ("检查当前配置是否包含要求的命令。", "核对命令所属的配置视图和参数，确认该行已经生效。"),
}
OBSERVED_PROBLEMS = {
    "ospf_interface_area": "互联口的运行区域与任务要求不一致。",
    "ospf_neighbor": "设备回显显示邻居状态尚未达到要求。",
    "route_protocol": "当前路由表中，目标前缀的路由未达到任务要求。",
    "reachability": "实测 Ping 收包数未达到要求。",
    "config_absent": "当前配置仍包含需要排查的命令。",
    "config_contains": "当前配置缺少任务要求的命令。",
}
FRAMEWORKS = {
    "ospf_interface_area": "先确认当前采用的配置方式。接口方式用 interface [互联接口] → ospf enable [进程号] area [区域]。进程方式用 ospf [进程号] → area [区域] → network [接口地址] [反掩码]。在 eNSP 修改后，等待复测。",
    "ospf_neighbor": "在两端确认 [互联口] 和 [Area]，检查 [对端 Router ID] 的 State。每次只调整已查明的一个参数，再观察邻居。",
    "route_protocol": "在源设备确认 [目标前缀] 的路由来源和 [下一跳]，在发布设备检查 [目标接口] 是否纳入 [路由进程]，修改后复查选中路由。",
    "reachability": "从 [源设备] 检查 [目标地址] 的路由，逐段复查 [下一跳]，再发起 Ping 并核对收包数。",
    "config_absent": "找到 [配置视图]，核对 [待移除命令] 及影响，然后用当前配置验证。",
    "config_contains": "找到 [配置视图]，自己填写 [命令] 和 [参数]，然后用当前配置验证。",
}
DEFAULT = {
    "title": "OSPF 邻接与路由验收",
    "description": "让 R1 通过 OSPF 学到 R2 的 Loopback0，并恢复端到端连通。核对互联口区域、邻居状态、路由来源和收发统计。",
    "topology": "R1 -- R2",
    "hint_limit": 3,
    "goals": [
        {"title": "核对 R2 互联口的 OSPF 区域", "kind": "ospf_interface_area", "device": "R2", "target": "GigabitEthernet0/0/0", "expected": "0",
         "solution": "若互联口使用接口级 OSPF 配置，在 R2 的 GigabitEthernet0/0/0 接口视图中将进程 1 的区域改为 Area 0。\nospf enable 1 area 0\n然后等邻居重新建立，再核对路由。"},
        {"title": "R1 与 R2 的 OSPF 邻居达到 Full", "kind": "ospf_neighbor", "device": "R1", "target": "2.2.2.2", "expected": "Full"},
        {"title": "R1 通过 OSPF 学到 R2 的 Loopback0", "kind": "route_protocol", "device": "R1", "target": "10.2.2.2/32", "expected": "OSPF"},
        {"title": "R1 到 R2 的 Loopback0 五包全通", "kind": "reachability", "device": "R1", "target": "10.2.2.2", "expected": "pass"},
    ],
}
ENSP_SAMPLE = {
    **DEFAULT,
    "title": "eNSP 单区域 OSPF 监测",
    "topology": "R1 -- CLOUD1 -- R2\nR3 -- CLOUD1",
    "goals": [
        {**DEFAULT["goals"][0], "solution": ""},
        {**DEFAULT["goals"][1], "target": "10.0.2.2"},
        {**DEFAULT["goals"][2], "target": "10.0.2.0/24"},
        {**DEFAULT["goals"][3], "target": "10.0.2.2"},
    ],
}


def goal_command(goal):
    kind = goal["kind"]
    if kind == "reachability":
        return PING_PREFIX + goal["target"]
    return {"route_protocol": ROUTES, "ospf_neighbor": PEERS}.get(kind, CONFIG)


def watch_plan(assignment, tools, devices):
    available = {}
    for item in tools:
        fn = item["function"]
        name = fn["name"]
        options = fn["parameters"]["properties"]
        if name in devices and set(options) == {"command"}:
            for command in options["command"]["enum"]:
                device = devices[name]
                available.setdefault((device.casefold(), command), {
                    "device": device, "tool": name, "arguments": {"command": command}})
    goals = assignment["goals"]
    targets = [(goal["device"].casefold(), goal_command(goal)) for goal in goals]
    required = set(targets)
    for device in dict.fromkeys(goal["device"].casefold() for goal in goals if goal["kind"] == "ospf_interface_area"):
        check = (device, OSPF_INTERFACES)
        if (device, INTERFACES) in available:
            targets.append(check)
            required.add(check)
    for device, _ in list(dict.fromkeys(targets)):
        targets.extend((device, command) for command in (INTERFACES, PEERS))
    if not required.intersection(available):
        return []
    for node in assignment_topology(assignment)["nodes"]:
        targets.append((node["id"].casefold(), INTERFACES))
    return [available[key] for key in dict.fromkeys(targets) if key in available]


def usable_observation(source):
    command = source["command"]
    if not command.startswith(PING_PREFIX):
        return True
    target = command.removeprefix(PING_PREFIX)
    latest = next((row for row in reversed(parse_ping_records(source["lines"], command=command))
                   if row["target"] == target), None)
    return latest is not None and latest["sent"] == 5


def assess(assignment, checks, outputs):
    sources = {}
    devices = {}
    for index, (check, output) in enumerate(zip(checks, outputs), 1):
        name = check["device"]
        devices[name] = devices.get(name, False) or output is not None
        if output is None:
            continue
        key = f"capture:{index}"
        sources[key] = {"source_id": key, "kind": "submitted_command_output",
            "device": check["device"], "command": check["arguments"]["command"],
            "lines": safe_text(output).splitlines(), "complete": True, "collected": True}
    result = check_goals(assignment["goals"],
                         {key: source for key, source in sources.items() if usable_observation(source)})
    return {"checks": result["checks"], "captures": list(sources.values()), "devices": devices,
            "topology": assignment_topology(assignment, sources),
            "updated_at": datetime.now(timezone.utc).isoformat()}


def assignment_topology(assignment, sources=None):
    topology = {"source_id": "topology", "kind": "submitted_material", "device": "课堂拓扑.txt",
                "lines": assignment["topology"].splitlines()}
    network = build_map({**(sources or {}), "topology": topology})
    return {"nodes": [{"id": node["id"], "interfaces": node["interfaces"]} for node in network["nodes"]],
            "edges": network["links"]}


def assignment_fields(raw):
    if not isinstance(raw, dict) or set(raw) - {"title", "description", "topology", "hint_limit", "goals"}:
        raise ValueError("请填写实验名称、说明、拓扑、提示上限与验收目标")
    result = {}
    for key, limit in (("title", 120), ("description", 2000), ("topology", 600)):
        value = raw.get(key, "")
        if not isinstance(value, str) or len(value) > limit or (key == "title" and not value.strip()):
            raise ValueError("实验名称、说明或拓扑超出长度限制")
        result[key] = value.strip()
    hint_limit, goals = raw.get("hint_limit", 2), raw.get("goals")
    if type(hint_limit) is not int or hint_limit not in (1, 2, 3) or not isinstance(goals, list) or not 1 <= len(goals) <= 8:
        raise ValueError("请配置 1～8 个验收目标与 Lv1～Lv3 提示上限")
    result.update(hint_limit=hint_limit, goals=[])
    for index, goal in enumerate(goals, 1):
        fields = {"title", "kind", "device", "target", "expected"}
        if not isinstance(goal, dict) or not fields <= set(goal) or set(goal) - fields - {"solution"}:
            raise ValueError("每个目标须填写名称、类型、设备、目标和期望值")
        solution = goal.get("solution", "")
        if not isinstance(solution, str) or len(solution) > 1500:
            raise ValueError("单项解答最多 1500 字")
        item = {field: goal[field] for field in fields}
        validate_goal_fields({**item, "id": str(index), "instruction": {}})
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,39}", item["device"]):
            raise ValueError("每个目标须填写明确的实验设备名称")
        item.update(id=str(index), solution=solution.strip(),
                    instruction={"source_id": "assignment", "device": "课堂实验要求", "line": index, "quote": item["title"]})
        result["goals"].append(item)
    if len({(g["kind"], g["device"].casefold(), g["target"].casefold()) for g in result["goals"]}) != len(goals):
        raise ValueError("请合并重复的验收目标")
    return result


DEFAULT_ASSIGNMENT = assignment_fields(DEFAULT)


def public_assignment(assignment):
    return {**assignment, "topology_preview": assignment_topology(assignment),
            "goals": [{key: value for key, value in goal.items() if key != "solution"} for goal in assignment["goals"]]}


def grade(assignment, snapshot, levels, manual, history):
    checks = (snapshot or {}).get("checks", [])
    passed = [item["id"] for item in checks if item["status"] == "passed"]
    size = len(assignment["goals"])
    autonomy = round(30 * sum({1: 1, 2: .8, 3: 0}[levels.get(key, 1)] for key in passed) / size, 1)
    observation = sum(manual.get(key, 0) > 0 for key in passed) / size
    practice = round(10 * max(observation, (history or {}).get("practice_credit", 0)), 1)
    result = round(60 * len(passed) / size, 1)
    return {"passed": len(passed), "total": size, "result": result,
            "process": round(autonomy + practice, 1), "autonomy": autonomy, "practice": practice,
            "score": round(result + autonomy + practice, 1) if snapshot else None}


def history_credit(assignment, report):
    """Count changes bracketed by terminal observations on the same lab device."""
    devices = {goal["device"].casefold() for goal in assignment["goals"]}
    recorded_changes = {entry["event_id"] for entry in report["changes"]}
    observed = set()
    pending = Counter()
    changes = verified = unresolved = 0
    for event in report["events"]:
        device = event["device"].casefold()
        if device not in devices:
            continue
        if event["status"] == "error" and not event["recovered"]:
            unresolved += 1
        if event["status"] != "returned":
            continue
        # Returned events include the next prompt in their response evidence.
        if event["category"] in {"inspect", "test"} and len(event["response_evidence"]) > 1:
            observed.add(device)
            verified += pending.pop(device, 0)
        elif event["category"] == "configure" or event["id"] in recorded_changes:
            changes += 1
            if device in observed:
                pending[device] += 1
    return round(verified / changes / (1 + unresolved), 2) if changes else 0


def append_event(progress, kind, **details):
    entry = {"kind": kind, "at": datetime.now(timezone.utc).isoformat(), **details}
    progress["events"] = [*progress.get("events", [])[-59:], entry]


def capture_states(snapshot, *, command=None):
    return {(item["device"], item["command"]): observation_state(item["command"], "\n".join(item["lines"]))
            for item in (snapshot or {}).get("captures", []) if command is None or item["command"] == command}


class Classroom:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            create_classroom_tables(db)

    def is_teacher(self, user):
        ids = os.environ.get("LABAGENT_TEACHER_IDS", "").split(",")
        return user["id"] in {item.strip() for item in ids}

    def require_teacher(self, user):
        if not self.is_teacher(user):
            raise SignInError("当前账号没有教师权限", 403)

    def create(self, user, raw):
        self.require_teacher(user)
        assignment = assignment_fields(raw)
        with self.store.connect() as db:
            code = secrets.token_hex(5).upper()
            db.execute("INSERT INTO classroom_assignments VALUES (?,?,?)", (code, user["id"], json.dumps(assignment, ensure_ascii=False)))
        return {"code": code, "assignment": public_assignment(assignment)}

    def assignments(self, user):
        self.require_teacher(user)
        with self.store.connect() as db:
            return [{"code": code, "title": json.loads(value)["title"]} for code, value in db.execute(
                "SELECT code,assignment FROM classroom_assignments WHERE teacher=? ORDER BY rowid DESC", (user["id"],))]

    def _assignment(self, db, owner, code, *, teacher=False):
        if code == PRACTICE and not teacher:
            return DEFAULT_ASSIGNMENT
        membership = "teacher=?" if teacher else "EXISTS(SELECT 1 FROM classroom_students WHERE code=a.code AND student=?)"
        row = db.execute("SELECT assignment FROM classroom_assignments a WHERE code=? AND " + membership,
                         (code, owner)).fetchone()
        if not row:
            raise SignInError("当前账号无法访问这项课堂实验", 403)
        return json.loads(row[0])

    def join(self, owner, code):
        if not isinstance(code, str):
            raise ValueError("请填写课堂任务码")
        code = code.strip().upper()
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM classroom_assignments WHERE code=?", (code,)).fetchone():
                raise ValueError("课堂任务码无效")
            db.execute("INSERT OR IGNORE INTO classroom_students(code,student) VALUES (?,?)", (code, owner))
        return code

    def assignment(self, owner, code):
        with self.store.connect() as db:
            return self._assignment(db, owner, code)

    def prepare_snapshot(self, owner, code, checks, outputs):
        return assess(self.assignment(owner, code), checks, outputs)

    def publish(self, owner, code, snapshot):
        with self.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO classroom_students(code,student) VALUES (?,?)", (code, owner))
            saved, raw = db.execute("SELECT snapshot,progress FROM classroom_students WHERE code=? AND student=?",
                                    (code, owner)).fetchone()
            previous = json.loads(saved) if saved else None
            old_checks = {item["id"]: item["status"] for item in (previous or {}).get("checks", [])}
            score = {"passed": sum(item["status"] == "passed" for item in snapshot["checks"]),
                     "total": len(snapshot["checks"])}
            changed_goals = [item["title"] for item in snapshot["checks"] if old_checks.get(item["id"]) != item["status"]]
            old_states, new_states = capture_states(previous), capture_states(snapshot)
            before = (previous or {}).get("devices", {})
            devices = snapshot.get("devices", {})
            edited = sorted({key[0] for key in old_states.keys() & new_states.keys()
                             if key[1] == CONFIG and old_states[key] != new_states[key]})
            progress = json.loads(raw)
            if not previous:
                append_event(progress, "sample", **score)
            if edited:
                append_event(progress, "configuration", devices=edited)
            if previous and before != devices:
                affected = sorted(name for name in before.keys() | devices.keys() if devices.get(name) != before.get(name))
                append_event(progress, "devices", devices=affected)
            if previous and changed_goals:
                append_event(progress, "retest", goals=changed_goals, **score)
            progress["last_sample_at"] = snapshot["updated_at"]
            if snapshot.get("captures"):
                progress["last_read_at"] = snapshot["updated_at"]
            if changed_goals or before != devices or old_states != new_states or not previous:
                saved = json.dumps(snapshot, ensure_ascii=False)
            db.execute("UPDATE classroom_students SET snapshot=?,progress=? WHERE code=? AND student=?",
                       (saved, json.dumps(progress, ensure_ascii=False), code, owner))

    def record_watch(self, owner, code, enabled):
        with self.store.connect() as db:
            self._record_event(db, owner, code, "watch_started" if enabled else "watch_stopped")

    @staticmethod
    def _record_event(db, owner, code, kind, **details):
        db.execute("INSERT OR IGNORE INTO classroom_students(code,student) VALUES (?,?)", (code, owner))
        raw = db.execute("SELECT progress FROM classroom_students WHERE code=? AND student=?", (code, owner)).fetchone()[0]
        progress = json.loads(raw)
        append_event(progress, kind, **details)
        db.execute("UPDATE classroom_students SET progress=? WHERE code=? AND student=?",
                   (json.dumps(progress, ensure_ascii=False), code, owner))

    @staticmethod
    def _record(assignment, row):
        snapshot, levels, manual, history = [json.loads(value) if value else None for value in row[:4]]
        progress = json.loads(row[6])
        return {"snapshot": snapshot, "levels": levels or {}, "manual": manual or {}, "history": history,
                "grade": grade(assignment, snapshot, levels or {}, manual or {}, history),
                "teacher_score": row[4], "feedback": row[5], "timeline": progress.get("events", []),
                "last_sample_at": progress.get("last_sample_at"),
                "last_read_at": progress.get("last_read_at")}

    def student(self, owner, code):
        with self.store.connect() as db:
            assignment = self._assignment(db, owner, code)
            row = db.execute("SELECT snapshot,levels,manual,history,score,feedback,progress FROM classroom_students WHERE code=? AND student=?",
                             (code, owner)).fetchone()
        return {"assignment": public_assignment(assignment),
                **self._record(assignment, row or (None, None, None, None, None, "", "{}"))}

    def monitor(self, user, code, student=None):
        self.require_teacher(user)
        with self.store.connect() as db:
            assignment = self._assignment(db, user["id"], code, teacher=True)
            rows = db.execute("""SELECT s.student,u.display_name,s.snapshot,s.levels,s.manual,s.history,s.score,s.feedback,s.progress
                FROM classroom_students s JOIN personal_users u ON s.student=u.id
                WHERE s.code=? AND (? IS NULL OR s.student=?) ORDER BY u.display_name,s.student""",
                (code, student, student)).fetchall()
        records = []
        for student_id, name, *row in rows:
            record = self._record(assignment, row)
            if not student:
                snapshot = record.pop("snapshot")
                checks = (snapshot or {}).get("checks", [])
                blocker = next((check for check in checks if check["status"] == "failed"), None)
                if blocker is None:
                    blocker = next((check for check in checks if check["status"] == "needs_evidence"), None)
                record["blocker"] = {"title": blocker["title"], "detail": blocker["detail"]} if blocker else None
                record["updated_at"] = (snapshot or {}).get("updated_at")
                record["devices"] = (snapshot or {}).get("devices", {})
                record.pop("history")
                record.pop("timeline")
            records.append({"id": student_id, "name": name, **record})
        return {"assignment": public_assignment(assignment), "students": records}

    def guide(self, owner, code, goal_id, level):
        record = self.student(owner, code)
        assignment = record["assignment"]
        goal = next((g for g in assignment["goals"] if g["id"] == goal_id), None)
        if not goal or type(level) is not int or not 1 <= level <= assignment["hint_limit"]:
            raise ValueError("这项实验未开放该提示级别")
        if level > 1:
            self._activity(owner, code, goal_id, "levels", level, title=goal["title"])
        first, second = GUIDANCE[goal["kind"]]
        snapshot = record["snapshot"] or {}
        current = next((item for item in snapshot.get("checks", []) if item["id"] == goal_id), None)
        state = current["status"] if current else "needs_evidence"
        if state == "passed":
            finding = "最新设备回显已满足这项目标。"
        elif state == "failed":
            finding = OBSERVED_PROBLEMS[goal["kind"]]
        else:
            finding = "等待该目标的设备证据。"
        direction = {1: first, 2: second, 3: FRAMEWORKS[goal["kind"]]}[level]
        references = (current["evidence"] if current and level > 1 else [])
        return {"level": level, "finding": finding, "text": direction, "evidence": references,
                "command": goal_command(goal), "device": goal["device"], "target": goal["target"]}

    def _activity(self, owner, code, goal_id, column, value, *, title=None):
        with self.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO classroom_students(code,student) VALUES (?,?)", (code, owner))
            current = json.loads(db.execute(f"SELECT {column} FROM classroom_students WHERE code=? AND student=?",
                                            (code, owner)).fetchone()[0])
            previous = current.get(goal_id, 0)
            current[goal_id] = max(previous, value) if column == "levels" else previous + value
            db.execute(f"UPDATE classroom_students SET {column}=? WHERE code=? AND student=?",
                       (json.dumps(current), code, owner))
            if column == "manual":
                self._record_event(db, owner, code, "manual_check", goal=goal_id)
            elif value > previous:
                self._record_event(db, owner, code, "hint", goal=goal_id, title=title, level=value)

    def record_check(self, owner, code, goal_id):
        self._activity(owner, code, goal_id, "manual", 1)

    def submit_history(self, owner, code, text):
        assignment = self.assignment(owner, code)
        if not isinstance(text, str) or not 0 < len(text) <= 80_000:
            raise ValueError("请粘贴 8 万字以内的终端操作记录")
        source = {"source_id": "history", "kind": "submitted_material", "device": "终端操作.log",
                  "lines": safe_text(text).splitlines()}
        report = inspect_history({"history": source}, full=True)
        if not report["events"]:
            raise ValueError("没有找到带设备提示符的终端命令")
        report["practice_credit"] = history_credit(assignment, report)
        report["events"] = report["events"][-80:]
        report = {key: report[key] for key in ("event_count", "error_count", "unresolved_error_count", "events", "practice_credit")}
        with self.store.connect() as db:
            db.execute("INSERT INTO classroom_students(code,student,history) VALUES (?,?,?) "
                       "ON CONFLICT(code,student) DO UPDATE SET history=excluded.history",
                       (code, owner, json.dumps(report, ensure_ascii=False)))
            self._record_event(db, owner, code, "history", count=report["event_count"])

    def review(self, user, code, student, score, feedback):
        self.require_teacher(user)
        if score is not None and (type(score) not in (int, float) or not 0 <= score <= 100):
            raise ValueError("教师评分须在 0～100 分之间")
        if not isinstance(feedback, str) or len(feedback) > 2000:
            raise ValueError("评语最多 2000 字")
        with self.store.connect() as db:
            self._assignment(db, user["id"], code, teacher=True)
            if not db.execute("UPDATE classroom_students SET score=?,feedback=? WHERE code=? AND student=?",
                              (score, feedback.strip(), code, student)).rowcount:
                raise ValueError("该学生尚未加入任务")


def create_classroom_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS classroom_assignments(
        code TEXT PRIMARY KEY, teacher TEXT NOT NULL, assignment TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS classroom_students(
        code TEXT NOT NULL, student TEXT NOT NULL, snapshot TEXT,
        levels TEXT NOT NULL DEFAULT '{}', manual TEXT NOT NULL DEFAULT '{}', history TEXT,
        score REAL, feedback TEXT NOT NULL DEFAULT '', progress TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(code, student))""")
    if "progress" not in {row[1] for row in db.execute("PRAGMA table_info(classroom_students)")}:
        db.execute("ALTER TABLE classroom_students ADD COLUMN progress TEXT NOT NULL DEFAULT '{}'")


def restore_classroom_tables(source, target):
    create_classroom_tables(target)
    tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "classroom_assignments" not in tables and "classroom_students" not in tables:
        return
    users = {row[0] for row in target.execute("SELECT id FROM personal_users")}
    codes = {PRACTICE}
    for code, teacher, raw in source.execute("SELECT code,teacher,assignment FROM classroom_assignments"):
        if not isinstance(code, str) or not re.fullmatch(r"[A-F0-9]{10}", code) or teacher not in users:
            raise ValueError("课堂备份中的任务码或教师账号无效")
        value = json.loads(raw)
        value["goals"] = [{key: field for key, field in goal.items() if key not in {"id", "instruction"}} for goal in value["goals"]]
        normalized = assignment_fields(value)
        target.execute("INSERT INTO classroom_assignments VALUES (?,?,?)", (code, teacher, json.dumps(normalized, ensure_ascii=False)))
        codes.add(code)
    columns = {row[1] for row in source.execute("PRAGMA table_info(classroom_students)")}
    progress_column = "progress" if "progress" in columns else "'{}'"
    for row in source.execute(f"SELECT code,student,snapshot,levels,manual,history,score,feedback,{progress_column} FROM classroom_students"):
        code, student, snapshot, levels, manual, history, score, feedback, raw_progress = row
        if (code not in codes or student not in users or not isinstance(feedback, str) or
                (score is not None and (type(score) not in (int, float) or not 0 <= score <= 100)) or
                any(not isinstance(json.loads(value), dict) for value in (snapshot, levels, manual, history) if value is not None)):
            raise ValueError("课堂备份中的学生记录无效")
        if (not all(type(level) is int and 1 <= level <= 3 for level in json.loads(levels).values()) or
                not all(type(count) is int and count >= 0 for count in json.loads(manual).values())):
            raise ValueError("课堂备份中的提示或检查记录无效")
        progress = json.loads(raw_progress)
        if not isinstance(progress, dict) or not isinstance(progress.get("events", []), list) or any(
                not isinstance(event, dict) for event in progress.get("events", [])):
            raise ValueError("课堂备份中的实验过程无效")
        target.execute("INSERT INTO classroom_students VALUES (?,?,?,?,?,?,?,?,?)", row)
