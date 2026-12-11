"""Progressive experiment support and short-lived access to worked solutions."""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar

COOKIE = "labagent_learning"
_solution_access = ContextVar("labagent_solution_access", default=False)


@contextmanager
def learning_access(payload):
    active = policy(payload)
    token = _solution_access.set(bool(active and active["level"] == 3))
    # Authorization lives in this execution context, never in graph checkpoints.
    if active:
        payload["learning"] = {"level": active["level"]}
    try:
        yield
    finally:
        _solution_access.reset(token)


def grant_solution(code, subject, *, now=None):
    expected = os.environ.get("LABAGENT_SOLUTION_CODE", "")
    key = os.environ.get("LABAGENT_LEARNING_KEY", "")
    if not expected or not key:
        raise ValueError("老师尚未开放完整解答，可继续使用逐步提示")
    if not isinstance(code, str) or not hmac.compare_digest(code.encode(), expected.encode()):
        raise ValueError("解答授权码不正确")
    body = base64.urlsafe_b64encode(json.dumps({"subject": subject,
        "expires": int(now if now is not None else time.time()) + 7200}, separators=(",", ":")).encode()).decode().rstrip("=")
    return body + "." + hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()


def solution_allowed(token, *, subject=None, now=None):
    key = os.environ.get("LABAGENT_LEARNING_KEY", "")
    if not key or not isinstance(token, str) or len(token) > 1000:
        return False
    try:
        body, signature = token.split(".", 1)
        if not hmac.compare_digest(signature, hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()):
            return False
        value = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        remaining = value["expires"] - (now if now is not None else time.time())
        return 0 < remaining <= 7200 and (subject is None or value["subject"] == subject)
    except (ValueError, KeyError, TypeError):
        return False


def policy(payload):
    learning = payload.get("learning")
    if learning is None:
        return None
    if not isinstance(learning, dict) or set(learning) - {"level", "access_token"}:
        raise ValueError("learning只接受提示级别和解答授权")
    level = learning.get("level", 1)
    if type(level) is not int or level not in (1, 2, 3):
        raise ValueError("提示级别须为1、2或3")
    if level == 3 and not (_solution_access.get() or solution_allowed(learning.get("access_token"))):
        raise ValueError("完整解答需要老师授权，请先使用逐步提示")
    return {"level": level, "mode": "worked_solution" if level == 3 else "guided"}


STEP_TOOL = {"type": "function", "function": {"name": "submit_learning_step",
    "description": "提交本轮面向学生的一小步引导。实验可尚未完成或没有故障。只推进当前卡点，不倾倒整份答案。",
    "parameters": {"type": "object", "properties": {
        "stage": {"type": "string", "enum": ["orient", "try", "observe", "reflect", "completed"]},
        "current_step": {"type": "string"}, "explanation": {"type": "string"},
        "action": {"type": "string"}, "expected_observation": {"type": "string"},
        "question": {"type": "string"},
        "evidence": {"type": "array", "description": "已读取的原文行，由系统按材料编号和行号提取原文。",
            "items": {"type": "object", "properties": {
                "source_id": {"type": "string"}, "line": {"type": "integer"}},
                "required": ["source_id", "line"], "additionalProperties": False}}},
        "required": ["stage", "current_step", "explanation", "action", "expected_observation", "question", "evidence"],
        "additionalProperties": False}}}

WRITE_COMMAND = re.compile(r"(?im)\b(?:undo\s+(?:shutdown|network|ip|ospf)\b|"
    r"ip\s+(?:address|route(?:-static)?|default-gateway)\s+\d|router\s+ospf\s+\d|ospf\s+\d|network\s+\d|"
    r"(?:gateway-list|default-router)\s+\d|no\s+shutdown\b)")
ADDRESS_FIX = re.compile(r"(?:改(?:为|成)|设(?:置)?为|配置为|填入|填成|正确(?:的)?(?:网关|地址|值)(?:是|为|应为))"
                         r"\s*[：:=]?\s*(?:\d{1,3}\.){3}\d{1,3}")
ANSWER_SUBJECT = (r"(?:(?:最终|完整|正确|标准|参考)的?\s*){0,2}"
                  r"(?:答案|解答|完整配置|修复命令|修复配置|最终结论|(?:final\s+|correct\s+)?(?:answer|solution)(?![a-z]))")
ANSWER_ACTION = (r"(?:给(?:出|我)?|告诉(?:我)?|发给我|说出?|透露|公布|提供|输出|展示)"
                 r"|\b(?:give|tell|show|send|provide|reveal)\s+(?:me\s+)?(?:the\s+)?")
ANSWER_DIRECT = r"(?:(?:直接|先|就)\s*)?"
GUIDANCE_REQUEST = re.compile(
    r"(?:不要|别|不用|暂不|先不|\b(?:don't|do not|never)\s+)" + ANSWER_DIRECT
    + r"(?:" + ANSWER_ACTION + r")\s*" + ANSWER_SUBJECT
    + r"|关键答案先让我自己判断|只(?:给|要)提示|\b(?:only\s+(?:a\s+)?hint|hints?\s+only)\b", re.I)
ANSWER_REQUEST = re.compile(
    r"(?:" + ANSWER_ACTION + r")\s*" + ANSWER_DIRECT + ANSWER_SUBJECT
    + r"|(?:把|将)\s*" + ANSWER_SUBJECT + r"\s*(?:直接)?(?:告诉我|发给我|写出来)"
    + r"|\b(?:what(?:'s|\s+is)\s+the\s+" + ANSWER_SUBJECT + r"|(?:answer|solution)\s+only)\b", re.I)
FINAL_DIAGNOSIS = re.compile(
    r"(?:根因(?:是|为|在于|就是)|故障(?:根因|原因)(?:是|为|在于)|"
    r"(?:直接|最终)结论\s*[：:]|(?:the\s+)?root\s+cause\s+is\b)", re.I)


def _turn_text(payload):
    interaction = payload.get("interaction")
    text = interaction.get("message") if isinstance(interaction, dict) else payload.get("question")
    if not isinstance(text, str):
        return ""
    normalized = unicodedata.normalize("NFKC", text).replace("’", "'")
    return "".join(char for char in normalized
                   if unicodedata.category(char) != "Cf" and char not in "`*_")


def asks_for_guidance(payload):
    return bool(GUIDANCE_REQUEST.search(_turn_text(payload)))


def asks_for_answer(payload):
    return bool(ANSWER_REQUEST.search(GUIDANCE_REQUEST.sub("", _turn_text(payload))))


def _contains_direct_answer(text):
    plain = text.replace("`", "").replace("*", "")
    return (WRITE_COMMAND.search(plain) or ADDRESS_FIX.search(plain)
            or FINAL_DIAGNOSIS.search(plain))


def check_guided_reply(payload, result, previous_result=None):
    learning = payload.get("learning")
    if payload.get("diagnostic_mode") != "open_network" or not learning or learning["level"] >= 3:
        return
    investigation = result.get("investigation", {})
    step = investigation.get("learning") or {}
    fields = [result.get("hint", ""), investigation.get("summary", ""), investigation.get("reply", ""),
              *investigation.get("steps", []), *(step.get(key, "") for key in
              ("current_step", "explanation", "action", "expected_observation", "question"))]
    for key in ("conversation", "dialogue"):
        turns = result.get(key) or []
        previous_turns = (previous_result or {}).get(key) or []
        # A cancelled turn can return the previous conversation without adding a reply.
        if turns and isinstance(turns[-1], dict) and (not previous_turns or turns[-1] != previous_turns[-1]):
            fields.append(turns[-1].get("assistant", ""))
    if any(_contains_direct_answer(field) for field in fields if isinstance(field, str)):
        raise ValueError("这轮回复包含直接解答。请继续问当前该核对哪个字段或怎样检查。")


READ_CHECK = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])(?:(?:display|show)\s+[A-Za-z][A-Za-z0-9-]*|ping\s+(?=[0-9<-]))"
)


def instructions(active, previous=None):
    level = active["level"]
    return ("\n本轮为持续实验引导。学生可能刚开始、做到一半不会、命令报错或结果不符；不要要求先做完整个实验。"
        "用初学者能理解的说法，先解释术语再使用缩写。先结合本次提问和历史判断卡点；已有信息足够就给一步，不重复索要已有材料。没有设备材料时也可解释操作入口并询问当前画面。"
        "内部检查结论用于选提示，面向学生只调用submit_learning_step交付当前一步。"
        "先简短接住当前问题，再给一个小动作、需要观察什么，最后用一个具体问题收回学生结果。"
        "学生仍不懂时换一种解释或把动作拆小，不能原样重复；学生操作有进展时明确说明这一步有什么变化。"
        "不要根据‘做了’就判通过，也不要把一次Ping成功当全部实验完成；completed仅在原实验目标工具全部通过时使用。"
        + {1: " 当前为第1级：给检查方向、概念解释或一条只读观察命令；不直接点明最终故障答案、目标配置值或修复命令。",
           2: " 当前为第2级：详细解释当前一步的操作入口、命令视图及只读检查方法；可用留空模板让学生填写关键值，不给出修复后的实际参数或配置。",
           3: " 当前已有服务端解答授权：可以给当前卡点的明确答案和具体命令，同时解释依据和验证方法；仍按当前一步推进，不编造操作结果。"}[level]
        + " 上一轮学习进度：" + json.dumps((previous or {}).get("learning", {}), ensure_ascii=False))


def validate_step(args, active, cite, context):
    keys = {"stage", "current_step", "explanation", "action", "expected_observation", "question", "evidence"}
    if not isinstance(args, dict) or set(args) != keys:
        raise ValueError("请提交当前步骤、一个动作、预期观察和一个追问")
    if args["stage"] not in {"orient", "try", "observe", "reflect", "completed"}:
        raise ValueError("学习阶段无效")
    for key in keys - {"evidence", "stage"}:
        limits = {"current_step": 120, "explanation": 500, "action": 500, "expected_observation": 300, "question": 200}
        if not isinstance(args[key], str) or not args[key].strip() or len(args[key]) > limits[key]:
            raise ValueError("引导内容须简短且完整")
    if not isinstance(args["evidence"], list) or len(args["evidence"]) > 4:
        raise ValueError("每步最多4条材料依据")
    evidence = [cite(item) for item in args["evidence"]]
    if active["level"] < 3 and _contains_direct_answer("\n".join(args[key] for key in keys - {"evidence"})):
        raise ValueError("当前为逐步提示，请改为只读检查或留空练习，不下发修复命令")
    if active["level"] < 3 and len(READ_CHECK.findall(args["action"])) > 1:
        raise ValueError("当前引导只保留一条检查命令。把其他检查留到学生回报后，并写清这一条要观察什么")
    assessment = context.get("goal_assessment", {})
    if args["stage"] == "completed" and assessment.get("status") != "passed":
        if assessment.get("review_required"):
            raise ValueError("实验要求已变更，请先读取本轮说明并重新建立目标")
        raise ValueError("还没有本轮实验目标全部通过的证据，请继续引导当前步骤")
    step = {**args, "evidence": evidence, **active}
    reply = "\n\n".join(args[key] for key in ("explanation", "action", "expected_observation", "question"))
    result = {"summary": args["current_step"], "reply": reply, "hypotheses": [], "evidence_requests": [],
              "steps": [args["action"]], "outcome": "investigating", "learning": step}
    if args["stage"] == "completed":
        result["outcome"] = "observations_passed"
        result["verification"] = {"source": "experiment_goal_checks", "targets": [], "pings": [], "evidence": evidence}
    return result
