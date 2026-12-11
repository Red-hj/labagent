"""Keep a curated local MCP lab reachable by LabAgent through outbound HTTPS."""
import argparse
from contextlib import ExitStack
import getpass
from hashlib import sha256
from http.client import IncompleteRead
import json
from pathlib import Path
import re
import secrets
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, build_opener, ProxyHandler
import webbrowser

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SITE = "https://labagent-15yh.onrender.com"
sys.path.insert(0, str(ROOT))
from labagent.mcp_client import LabMCPTools, MCPError, NoRedirect
from labagent.device_console import ConsoleError, ensp_console_ports, ping_commands, validate_devices
from labagent.local_materials import LocalMaterials
from labagent.observation_text import LOCAL_FILE_TOOL, safe_text
from labagent.project_binding import find_project, remember_project, select_topology, task_code


class Website:
    def __init__(self, url):
        parsed = urlparse(url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/") or not parsed.netloc or not (
                parsed.scheme == "https" or parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}):
            raise MCPError("请填写LabAgent网站根地址（公网须为HTTPS）")
        self.url, self.token = url.rstrip("/"), None
        self.opener = build_opener(ProxyHandler({}), NoRedirect()) if parsed.hostname in {"127.0.0.1", "localhost", "::1"} else build_opener(NoRedirect())

    def post(self, path, data):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            with self.opener.open(Request(self.url + path, data=json.dumps(data, ensure_ascii=False).encode(), headers=headers), timeout=40) as response:
                raw = response.read(180_001)
                if len(raw) > 180_000:
                    raise MCPError("网站响应过大，请检查网站版本或本次采集状态")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise MCPError("网站响应格式无效，请确认网站地址与版本")
                return result
        except HTTPError as error:
            if error.code == 401:
                raise PermissionError("连接已失效，请在网站重新生成连接码") from None
            if error.code in {408, 429} or 500 <= error.code <= 599:
                raise ConnectionError("LabAgent 网站暂时无法处理连接请求") from None
            raise MCPError("网站拒绝了连接请求，请检查连接码、版本或本次采集状态") from None
        except MCPError:
            raise
        except ValueError:
            raise MCPError("网站未返回有效JSON，请确认网站地址与版本") from None
        except (URLError, OSError, IncompleteRead):
            raise ConnectionError("暂时无法连接LabAgent网站") from None


def execute_job(lab, website, job):
    """Do not replay a command if result delivery fails after it executed."""
    if not isinstance(job, dict) or not isinstance(job.get("id"), str):
        raise MCPError("网站未返回有效采集请求")
    try:
        if not isinstance(job.get("tool"), str) or job["tool"] not in lab.bindings:
            raise MCPError("网站请求的检查未在本机开放")
        result = lab.execute(job["tool"], job.get("arguments", {}))
    except (MCPError, ValueError, KeyError):
        website.post("/api/lab/agent/result", {"id": job.get("id"), "error": "observation_failed"})
        return False
    website.post("/api/lab/agent/result", {"id": job["id"], "result": result})
    return True


def authorize_watch(website, task, catalog, *, mode=None, project=None):
    secret = secrets.token_urlsafe(32)
    request_id = sha256(secret.encode("ascii")).hexdigest()
    consent = {"authorize": request_id}
    if mode:
        consent["mode"] = mode
    if project:
        consent["project"] = project[:120]
    url = website.url + "/live-lab?" + urlencode({"code": task}) + "#" + urlencode(consent)
    print("请在打开的网页中核对授权内容。", flush=True)
    if not webbrowser.open(url):
        print("浏览器未自动打开，请访问：" + url, flush=True)
    payload = {"authorization": secret, **({"prepare": True} if catalog is None else catalog)}
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        try:
            grant = website.post("/api/lab/agent/claim", payload)
        except ConnectionError:
            pass
        else:
            if grant.get("state") != "waiting":
                return {**grant, "authorization": secret} if catalog is None else grant
        time.sleep(2)
    raise MCPError("本次授权已超时，请重新打开实验连接助手")


class WatchCollector:
    """Sample one check at a time so browser requests can run between checks."""
    def __init__(self, lab, website):
        self.lab, self.website = lab, website
        self.watch_id, self.next_sample = None, 0
        self.results = []
        self.pending = None

    def update(self, watch):
        watch_id = watch["id"] if watch else None
        if self.watch_id != watch_id:
            self.watch_id, self.next_sample = watch_id, 0
            self.results = []
            self.pending = None
        if not watch or time.monotonic() < self.next_sample:
            return
        if self.pending is not None:
            self.send_snapshot()
            return
        checks = watch["checks"]
        check = checks[len(self.results)]
        try:
            result = self.lab.execute(check["tool"], check["arguments"])
            if (result["device"].casefold() != check["device"].casefold()
                    or result["command"] != check["arguments"]["command"]):
                raise MCPError("设备或命令与本轮采集计划不符")
            text = safe_text(result["text"])
            value = text if text.strip() and len(text.encode()) <= 24_000 else None
        except (MCPError, ValueError, KeyError):
            value = None
        self.results.append(value)
        if len(self.results) < len(checks):
            return
        self.pending, self.results = self.results, []
        self.send_snapshot()

    def send_snapshot(self):
        try:
            self.website.post("/api/lab/agent/watch", {"id": self.watch_id, "outputs": self.pending})
        except MCPError:
            self.pending = None
            raise
        else:
            self.pending = None
        finally:
            self.next_sample = time.monotonic() + 8


def new_console_paths(path):
    path = path.resolve()
    if not path.is_relative_to(ROOT / "runtime"):
        raise MCPError("请将新配置保存在项目 runtime 目录，例如 runtime/mcp-ensp.json。")
    devices_path = path.with_name(path.stem + ".devices.json")
    if path.exists() or devices_path.exists():
        raise MCPError("配置文件已经存在。可直接运行 --probe 检查；需要另一份配置时，请在命令中指定新的 runtime 文件名。")
    return path, devices_path


def configure_console(path):
    path, devices_path = new_console_paths(path)
    print("配置 Huawei VRP 实验设备的 Telnet 控制台。", flush=True)
    print("先启动模拟设备，并在模拟器控制台完成首次登录，确认出现 <R1> 或 <Huawei> 等提示符。", flush=True)
    print("请按模拟器显示的控制台端口填写；主机地址默认为本机。", flush=True)
    devices = {}
    while len(devices) < 16:
        name = input("设备名称（例如 R1；直接回车结束）：").strip()
        if not name:
            break
        host = input("控制台主机（默认 127.0.0.1）：").strip() or "127.0.0.1"
        try:
            port = int(input("控制台端口：").strip())
        except ValueError:
            raise MCPError("请填写模拟器中的实际控制台端口数字。") from None
        if name in devices:
            raise MCPError("设备名称重复，请给每台设备使用不同名称。")
        destinations = input("实验 Ping 目标 IPv4（空格分隔，直接回车跳过）：").split()
        devices[name] = {"host": host, "port": port, "ping_targets": destinations}
        # Validate each entry before generating either file.
        validate_devices({"devices": devices})
    write_console_config(path, devices_path, devices)
    print(f"本地配置已保存：{path.relative_to(ROOT)}", flush=True)
    print(f"接下来运行：python scripts/connect_lab.py {path.relative_to(ROOT).as_posix()} --probe", flush=True)
    return 0


def write_console_config(path, devices_path, devices):
    normalized = validate_devices({"devices": devices})
    spec = {"command": sys.executable, "args": ["-B", "scripts/device_mcp.py",
        devices_path.relative_to(ROOT).as_posix()], "cwd": ".", "timeout": 25, "tools": {}}
    aliases = set(name.lower() for name in normalized)
    for index, (name, device) in enumerate(normalized.items(), 1):
        spec["tools"][name.lower()] = {"name": "device_exec", "effect": "observe", "device": name,
            "description": f"读取实验设备 {name} 的接口、路由、邻居与配置输出",
            "arguments": {"target": name}, "choices": {"command": device["commands"]}}
        if commands := ping_commands(device):
            alias = "ping_" + name.lower()
            if len(alias) > 25 or alias in aliases:
                alias = f"ping_{index}"
                while alias in aliases:
                    alias += "_"
            aliases.add(alias)
            spec["tools"][alias] = {"name": "device_ping", "effect": "observe", "device": name,
                "description": f"从 {name} 向已配置的实验目标发送五个 Ping 包",
                "arguments": {"target": name}, "choices": {"command": commands}}
    path.parent.mkdir(parents=True, exist_ok=True)
    with devices_path.open("x", encoding="utf-8") as target:
        json.dump({"devices": normalized}, target, ensure_ascii=False, indent=2)
    with path.open("x", encoding="utf-8") as target:
        json.dump({"servers": {"console": spec}}, target, ensure_ascii=False, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description="让LabAgent网站采集本机已配置的MCP实验输出；Ctrl+C断开")
    parser.add_argument("config", type=Path, nargs="?", default=Path("runtime/mcp-ensp.json"), help="本地MCP工具映射配置，不会上传配置或设备凭据")
    parser.add_argument("--site", help="网站根地址，覆盖连接包附带的目标地址")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--authorize", action="store_true", help="打开浏览器授权后自动连接并开始监测")
    mode.add_argument("--setup", action="store_true", help="交互生成内置 Huawei VRP 控制台配置")
    mode.add_argument("--probe", action="store_true", help="每台设备实际读取第一项检查，确认设备输出；无需连接码")
    mode.add_argument("--check", action="store_true", help="检查本机MCP连接并列出可用检查，然后退出；无需网站连接码")
    parser.add_argument("--task", default="practice", help="授权监测时打开的课堂任务码")
    parser.add_argument("--topology", type=Path, help="使用 eNSP .topo 自动配置本次监测的本机控制台")
    parser.add_argument("--workspace", type=Path, help="开放所选实验目录中的拓扑、配置和日志供网页按需读取")
    parser.add_argument("--auto-project", action="store_true", help="自动复用此课堂任务已授权的本机项目")
    args = parser.parse_args(argv)
    if (args.topology or args.workspace or args.auto_project) and not args.authorize:
        parser.error("自动项目、拓扑和目录选项需要与 --authorize 一起使用")
    if args.authorize:
        args.task = task_code(args.task)
        if args.task is None:
            parser.error("请填写课堂页显示的 10 位任务码，或用 practice 开始自主练习")
    if not args.config.is_absolute():
        args.config = ROOT / args.config
    try:
        if args.setup:
            return configure_console(args.config)
        if not (args.topology or args.workspace or args.auto_project) and not args.config.is_file():
            raise MCPError(f"未找到 MCP 配置文件：{args.config}。Huawei VRP 控制台可先运行 python scripts/connect_lab.py --setup；其他 MCP 服务按 docs/接口说明.md 配置。"
                           "可参考 data/examples/mcp-ensp.example.json；再把命令中的路径替换为实际配置文件。")
        with ExitStack() as stack:
            website, setup = None, None
            if not (args.check or args.probe):
                bundled_site = ROOT / "connector-site.txt"
                site = args.site if args.site is not None else (
                    bundled_site.read_text(encoding="utf-8").strip() if bundled_site.is_file() else DEFAULT_SITE)
                website = Website(site)
            if args.auto_project and not (args.workspace or args.topology):
                args.workspace, args.topology = find_project(ROOT, website.url, args.task)
                if not (args.workspace or args.topology):
                    args.topology = select_topology()
                    if args.topology is None:
                        return 0
            project = args.workspace or args.topology
            materials = LocalMaterials(args.workspace) if args.workspace else (
                LocalMaterials(args.topology.parent, filename=args.topology.name) if args.topology else None)
            mode = None
            devices = ensp_console_ports(args.topology) if args.topology else None
            if materials:
                print(f"已选择 {materials.directory.name}，可授权读取 {len(materials.files)} 份实验材料。", flush=True)
                if devices is None:
                    try:
                        devices = materials.console_ports()
                        if devices:
                            args.topology = materials.single_topology()
                    except ValueError as error:
                        print(str(error) + " 本次可连接目录材料。", flush=True)
                mode = "files_and_watch" if devices else "files"
                if devices is None:
                    args.config = None
            if devices:
                print(f"已从拓扑读到 {len(devices)} 台设备的控制台端口。", flush=True)
            if devices or materials:
                project_label = f"{args.workspace.name} / {args.topology.name}" if args.workspace and args.topology else project.name
                setup = authorize_watch(website, args.task, None, mode=mode, project=project_label)
                if setup.get("state") != "approved" or not isinstance(setup.get("ping_targets"), dict):
                    raise MCPError("网站未返回有效的本机实验授权，请检查网站版本。")
                expected_task = task_code(args.task)
                if args.auto_project and expected_task != "practice" and task_code(setup.get("task")) != expected_task:
                    raise MCPError("授权任务已切换，请回到对应课堂任务重新点击「开始实验」。")
            if devices:
                for name, device in devices.items():
                    device["ping_targets"] = setup["ping_targets"].get(name.casefold(), [])
                runtime = ROOT / "runtime"
                runtime.mkdir(exist_ok=True)
                folder = Path(stack.enter_context(TemporaryDirectory(prefix="ensp-watch-", dir=runtime)))
                args.config, devices_path = new_console_paths(folder / "mcp-ensp.json")
                write_console_config(args.config, devices_path, devices)
            lab = stack.enter_context(LabMCPTools(args.config, materials=materials))
            for warning in lab.warnings:
                print("提示：" + warning, file=sys.stderr, flush=True)
            if not lab.tools:
                raise MCPError("没有可用检查，请先用scripts/mcp_lab.py检查本地MCP配置")
            print("将向所选网站开放以下检查，设备凭据留在本机：", flush=True)
            for tool in lab.tools:
                fn = tool["function"]
                print("- " + fn["name"] + "：" + fn["description"], flush=True)
                for name, schema in fn["parameters"]["properties"].items():
                    print("  " + name + "：" + " / ".join(schema["enum"]), flush=True)
            if args.check:
                print("本机MCP自检通过，已发现上述检查；设备输出将在网页发起采集后读取。", flush=True)
                return 0
            if args.probe:
                for tool in lab.tools:
                    fn = tool["function"]
                    choices = {name: definition["enum"][0] for name, definition in fn["parameters"]["properties"].items()}
                    print("正在实际读取：" + fn["description"], flush=True)
                    try:
                        observed = lab.execute(fn["name"], choices)
                    except MCPError as error:
                        raise MCPError(str(error) + "。请检查设备启动、控制台端口，以及是否已完成首次登录。") from None
                    print(observed["device"] + " · " + observed["command"], flush=True)
                    print(observed["text"], flush=True)
                print("设备读取通过。运行相同命令并去掉 --probe，即可输入网页连接码并保持在线。", flush=True)
                return 0
            print(f"连接网站：{website.url}", flush=True)
            devices = {name: binding.get("device", server) for name, (server, binding) in lab.bindings.items()
                       if name != LOCAL_FILE_TOOL}
            devices = {tool: name for tool, name in devices.items()
                       if isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,39}", name)}
            catalog = {"tools": lab.tools, "watch_devices": devices}
            if setup is not None:
                grant = website.post("/api/lab/agent/claim", {**catalog, "authorization": setup["authorization"]})
            elif args.authorize:
                grant = authorize_watch(website, args.task, catalog, mode=mode)
            else:
                print("请在网站登录个人账号，打开‘连接我的实验电脑’生成连接码。", flush=True)
                code = getpass.getpass("连接码（输入隐藏）：").strip()
                grant = website.post("/api/lab/agent/claim", {**catalog, "code": code})
                code = ""
            token = grant.get("token")
            if not isinstance(token, str) or not token:
                raise MCPError("网站未返回有效连接令牌，请确认网站版本后重新配对")
            if setup and mode != "files":
                try:
                    remember_project(ROOT, website.url, setup.get("task"), args.workspace, args.topology)
                except OSError:
                    print("已连接。本次无法保存任务的自动连接记录。", flush=True)
            website.token = token
            watch = WatchCollector(lab, website)
            if mode == "files":
                print("已连接实验目录。可在网页的连接电脑面板读取材料；Ctrl+C停止。", flush=True)
            elif args.authorize:
                print("已连接，正在监测所选任务。回到网页查看设备采集状态；Ctrl+C停止。", flush=True)
            else:
                print("已连接。回到网页选择检查；Ctrl+C停止。最长8小时，网站重启后须重新配对。", flush=True)
            retry_delay = 0
            while True:
                try:
                    reply = website.post("/api/lab/agent/poll", {"watch": watch.watch_id, "sampling": bool(watch.results)})
                    if retry_delay:
                        print("已恢复连接，请回网页查看采集状态。", flush=True)
                        retry_delay = 0
                    job = reply.get("job")
                    if job:
                        print("正在读取一次设备输出…", flush=True)
                        try:
                            success = execute_job(lab, website, job)
                            print("输出已送回网页。" if success else "设备检查失败，请检查本地MCP或设备状态。", flush=True)
                        except (ConnectionError, MCPError):
                            print("本次输出未送达，未重复执行命令；请在网页手动重试。", flush=True)
                    try:
                        watch.update(reply.get("watch"))
                    except ConnectionError:
                        print("实时设备快照暂未送达，恢复连接后重试发送。", flush=True)
                    except MCPError:
                        print("实时设备快照暂未送达，下轮会重新核对。", flush=True)
                except ConnectionError:
                    if not retry_delay:
                        print("暂时无法联系网站，连接器将自动重试。请保留此窗口。", flush=True)
                    retry_delay = min(30, retry_delay * 2) if retry_delay else 2
                    time.sleep(retry_delay)
    except KeyboardInterrupt:
        print("\n本地连接已停止。网页将在稍后显示离线。")
    except EOFError:
        print("未读到设备配置，请在终端中运行 --setup。" if args.setup else "未读到连接码，请在终端中运行连接程序，或先用 --check 检查本机 MCP。", file=sys.stderr)
        return 1
    except (MCPError, ConsoleError, PermissionError, ConnectionError, OSError, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
