"""Account-scoped, temporary outbound connections to a student's MCP client.

Only observation requests and their results cross this channel. Pairing grants no
account/session access. Connections and unfinished requests expire on restart.
"""
import copy
from contextlib import contextmanager
import re
import secrets
import threading
import time

from .mcp_client import MCPError


class LabBridge:
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.condition = threading.Condition()
        self.connections = {}
        self.runtime_grants = {}

    def _drop(self, bridge_id):
        bridge = self.connections.pop(bridge_id)
        for token, grant in list(self.runtime_grants.items()):
            if grant["bridge_id"] == bridge_id:
                self.runtime_grants.pop(token)
        for job in bridge["jobs"].values():
            job["error"] = "实验连接已断开，请重新连接后手动采集"
            job["event"].set()
        self.condition.notify_all()

    def _expire(self):
        for bridge_id, bridge in list(self.connections.items()):
            if bridge["expires"] <= self.clock():
                self._drop(bridge_id)

    def create(self, owner, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise MCPError("请填写实验电脑名称（最多60字）")
        with self.condition:
            self._expire()
            # One active workstation per account keeps the destination unambiguous.
            for bridge_id, bridge in list(self.connections.items()):
                if bridge["owner"] == owner:
                    self._drop(bridge_id)
            bridge_id, code = secrets.token_hex(16), secrets.token_hex(8).upper()
            self.connections[bridge_id] = {"owner": owner, "name": name.strip(),
                "code": code, "expires": self.clock() + 300, "token": None,
                "last_seen": 0, "tools": [], "jobs": {}, "watch_lock": threading.Lock()}
            return {"id": bridge_id, "code": code, "expires_in": 300}

    @staticmethod
    def _catalog(tools):
        if not isinstance(tools, list) or not 1 <= len(tools) <= 32:
            raise MCPError("请在本地配置1～32个可用的设备检查")
        result, names = [], set()
        for item in tools:
            fn = item.get("function", {}) if isinstance(item, dict) else {}
            if not isinstance(fn, dict):
                raise MCPError("本地检查工具格式无效")
            name, description, schema = fn.get("name"), fn.get("description"), fn.get("parameters", {})
            if not isinstance(name, str) or not re.fullmatch(r"lab_[a-z0-9_]{1,60}", name) or name in names:
                raise MCPError("本地检查工具名称无效或重复")
            if not isinstance(description, str) or not 1 <= len(description) <= 600 or not isinstance(schema, dict):
                raise MCPError("本地检查工具说明无效")
            properties = schema.get("properties")
            if schema.get("type") != "object" or schema.get("additionalProperties") is not False or not isinstance(properties, dict) or len(properties) > 5:
                raise MCPError("本地检查须使用固定选项")
            if not isinstance(schema.get("required"), list) or not all(isinstance(k, str) for k in schema["required"]) or set(schema["required"]) != set(properties):
                raise MCPError("本地检查参数须明确列出")
            choices = {}
            for key, value in properties.items():
                values = value.get("enum") if isinstance(value, dict) else None
                if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,39}", key) or value.get("type") != "string" or not isinstance(values, list) or not 1 <= len(values) <= 30 or not all(isinstance(v, str) and len(v) <= 500 for v in values):
                    raise MCPError("本地检查只接受明确的文本选项")
                choices[key] = {"type": "string", "enum": list(values)}
            result.append({"type": "function", "function": {"name": name, "description": description,
                "parameters": {"type": "object", "properties": choices, "required": list(choices), "additionalProperties": False}}})
            names.add(name)
        return result

    def claim(self, code, tools, watch_devices=None):
        if not isinstance(code, str) or not re.fullmatch(r"[A-Fa-f0-9]{16}", code):
            raise MCPError("连接码格式不正确，请从网站复制完整连接码")
        catalog = self._catalog(tools)
        names = {tool["function"]["name"] for tool in catalog}
        if watch_devices is not None and (not isinstance(watch_devices, dict) or
                not set(watch_devices) <= names or not all(isinstance(name, str) and
                re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,39}", name) for name in watch_devices.values())):
            raise MCPError("实时监测设备名称无效")
        with self.condition:
            self._expire()
            bridge = next((b for b in self.connections.values() if b["code"] and secrets.compare_digest(b["code"], code.upper())), None)
            if not bridge:
                raise MCPError("连接码无效、已使用或已过期，请在网站重新生成")
            bridge.update(code=None, tools=catalog, token=secrets.token_urlsafe(32), watch_devices=watch_devices,
                          expires=self.clock() + 8 * 3600, last_seen=self.clock())
            return {"token": bridge["token"], "expires_in": 8 * 3600}

    def _agent(self, token):
        self._expire()
        if isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{40,60}", token):
            for bridge in self.connections.values():
                if bridge["token"] and secrets.compare_digest(bridge["token"], token):
                    return bridge
        raise PermissionError("本地连接已失效，请在网站重新配对")

    def status(self, owner):
        with self.condition:
            self._expire()
            for bridge_id, bridge in self.connections.items():
                if bridge["owner"] == owner:
                    return {"id": bridge_id, "name": bridge["name"],
                        "state": "waiting" if bridge["code"] else "online" if self.clock() - bridge["last_seen"] < 35 else "offline",
                        "tools": copy.deepcopy(bridge["tools"])}
            return None

    @contextmanager
    def runtime_connection(self, owner, base_url):
        """Issue one diagnosis a temporary view of its account's workstation."""
        token, connection = None, None
        with self.condition:
            bridge = self.status(owner) if owner and base_url else None
            if bridge and bridge["state"] == "online":
                token = secrets.token_urlsafe(32)
                self.runtime_grants[token] = {"owner": owner, "bridge_id": bridge["id"],
                    "expires": self.clock() + 600}
                connection = {"url": base_url.rstrip("/") + "/api/lab/runtime/collect",
                    "token": token, "tools": bridge["tools"]}
        try:
            yield connection
        finally:
            if token:
                with self.condition:
                    self.runtime_grants.pop(token, None)

    def runtime_collect(self, token, tool, arguments):
        with self.condition:
            self._expire()
            grant = self.runtime_grants.get(token) if isinstance(token, str) else None
            if not grant or grant["expires"] <= self.clock():
                raise PermissionError("本轮云端实验连接已结束，请在网站重新发起请求")
            owner, bridge_id = grant["owner"], grant["bridge_id"]
        return self.collect(owner, bridge_id, tool, arguments)

    def disconnect(self, owner, bridge_id):
        with self.condition:
            if not isinstance(bridge_id, str):
                raise MCPError("实验电脑编号无效")
            bridge = self.connections.get(bridge_id)
            if not bridge or bridge["owner"] != owner:
                raise MCPError("这台实验电脑未连接到当前账号")
            self._drop(bridge_id)

    def _poll(self, token, wait, watch_id=None):
        with self.condition:
            bridge = self._agent(token)
            bridge["last_seen"] = self.clock()
            self.condition.wait_for(lambda: any(not j["claimed"] for j in bridge["jobs"].values())
                or bridge not in self.connections.values()
                or (bridge.get("watch") or {}).get("id") != watch_id, timeout=wait)
            self._agent(token)  # Recheck disconnect/expiry while the poll was waiting.
            bridge["last_seen"] = self.clock()
            for job_id, job in bridge["jobs"].items():
                if not job["claimed"]:
                    job["claimed"] = True
                    return {"id": job_id, "tool": job["tool"], "arguments": copy.deepcopy(job["arguments"])}, copy.deepcopy(bridge.get("watch"))
            return None, copy.deepcopy(bridge.get("watch"))

    def poll(self, token, *, wait=15):
        return self._poll(token, wait)[0]

    def poll_with_watch(self, token, watch_id, sampling=False):
        job, watch = self._poll(token, 0 if sampling is True else 8, watch_id)
        return {"job": job, "watch": watch}

    def set_watch(self, owner, scope, build_plan=None, *, on_change=None):
        with self.condition:
            status = self.status(owner)
            if not status:
                if build_plan:
                    raise MCPError("请先连接自己的实验电脑")
                return
            bridge = self.connections[status["id"]]
            if build_plan is None:
                if (bridge.get("watch") or {}).get("scope") == scope:
                    if on_change:
                        on_change()
                    bridge.pop("watch", None)
                    self.condition.notify_all()
                return
            if status["state"] != "online" or not bridge.get("watch_devices"):
                raise MCPError("请使用新版连接器配对实验电脑")
            checks = build_plan(bridge["tools"], bridge["watch_devices"])
            if not checks:
                raise MCPError("连接器没有配置可核对本任务的设备检查")
            current = bridge.get("watch")
            if current and current["scope"] == scope and current["checks"] == checks:
                return
            if on_change:
                on_change()
            bridge["watch"] = {"id": secrets.token_hex(16), "scope": scope, "checks": checks}
            self.condition.notify_all()

    def watch_state(self, owner, scope):
        with self.condition:
            status = self.status(owner)
            if not status:
                return {"connection": "offline", "active": False, "last_seen_seconds": None}
            bridge = self.connections[status["id"]]
            return {"connection": status["state"], "active": (bridge.get("watch") or {}).get("scope") == scope,
                    "last_seen_seconds": int(self.clock() - bridge["last_seen"]) if bridge["token"] else None}

    def watch_check(self, owner, build_plan, device, command):
        with self.condition:
            status = self.status(owner)
            if not status or status["state"] != "online":
                raise MCPError("请先连接自己的实验电脑")
            bridge = self.connections[status["id"]]
            checks = build_plan(bridge["tools"], bridge.get("watch_devices") or {})
            match = next((item for item in checks if item["device"].casefold() == device.casefold()
                         and item["arguments"]["command"] == command), None)
            if not match:
                raise MCPError("连接器尚未配置这项检查")
        result = self.collect(owner, status["id"], match["tool"], match["arguments"])
        if result["device"].casefold() != match["device"].casefold() or result["command"] != command:
            raise MCPError("采集回显与当前检查的设备或命令不符，请核对实验电脑配置")
        return result

    def receive_watch(self, token, watch_id, outputs, prepare, publish):
        with self.condition:
            watch_lock = self._agent(token)["watch_lock"]
        # Keep snapshots for one workstation in order without blocking other workstations during grading.
        with watch_lock:
            with self.condition:
                bridge = self._agent(token)
                watch = bridge.get("watch")
                if not watch or watch["id"] != watch_id:
                    return False
                checks = watch["checks"]
            if not isinstance(outputs, list) or len(outputs) != len(checks) or any(
                    value is not None and (not isinstance(value, str) or len(value.encode()) > 24_000)
                    for value in outputs):
                raise MCPError("实时采集内容格式无效或过大")
            captures = [value if value and value.strip() else None for value in outputs]
            snapshot = prepare(bridge["owner"], watch["scope"], checks, captures)
            with self.condition:
                self._agent(token)
                if bridge.get("watch") is not watch:
                    return False
                publish(bridge["owner"], watch["scope"], snapshot)
                bridge["last_seen"] = self.clock()
                return True

    def finish(self, token, job_id, result=None, error=None):
        with self.condition:
            bridge = self._agent(token)
            if not isinstance(job_id, str):
                raise MCPError("采集编号无效")
            job = bridge["jobs"].get(job_id)
            if not job or not job["claimed"] or job["event"].is_set():
                raise MCPError("本次采集已结束或超时，未将迟到结果加入材料")
            if error is not None:
                # Local exceptions/credentials are never returned to the browser.
                job["error"] = "本地设备检查失败，请查看连接程序提示，再手动重试"
            else:
                if not isinstance(result, dict) or not all(isinstance(result.get(k), str) and 0 < len(result[k]) <= limit for k, limit in (("device", 120), ("command", 500), ("text", 100_000))):
                    raise MCPError("本地输出格式无效或过大")
                job["result"] = {k: result[k] for k in ("device", "command", "text")}
            bridge["last_seen"] = self.clock()
            job["event"].set()

    def collect(self, owner, bridge_id, tool, arguments, *, timeout=30):
        with self.condition:
            self._expire()
            if not isinstance(bridge_id, str):
                raise MCPError("实验电脑编号无效")
            bridge = self.connections.get(bridge_id)
            if not bridge or bridge["owner"] != owner:
                raise MCPError("这台实验电脑未连接到当前账号")
            if not bridge["token"] or self.clock() - bridge["last_seen"] >= 35:
                raise MCPError("实验电脑未连接，请先启动本地连接程序")
            fn = next((t["function"] for t in bridge["tools"] if t["function"]["name"] == tool), None)
            choices = fn["parameters"]["properties"] if fn else None
            if choices is None or not isinstance(arguments, dict) or set(arguments) != set(choices) or any(not isinstance(v, str) or v not in choices[k]["enum"] for k, v in arguments.items()):
                raise MCPError("请选择这台电脑已开放的检查选项")
            if bridge["jobs"]:
                raise MCPError("这台实验电脑正在采集，请等本次完成")
            job_id = secrets.token_hex(16)
            job = {"tool": tool, "arguments": copy.deepcopy(arguments), "claimed": False, "event": threading.Event()}
            bridge["jobs"][job_id] = job
            self.condition.notify_all()
        try:
            if not job["event"].wait(timeout):
                raise MCPError("等待实验电脑超时，未自动重复检查；请确认连接后手动重试")
            if job.get("error"):
                raise MCPError(job["error"])
            return job["result"]
        finally:
            with self.condition:
                bridge["jobs"].pop(job_id, None)
