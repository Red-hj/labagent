"""Read operator-selected Huawei VRP commands over a simulator's Telnet console.

The console transport follows RFC 854. Device addresses and command choices stay
in local configuration; this module never accepts a target address from a model.
"""
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import socket
import time
from xml.etree import ElementTree

DEFAULT_COMMANDS = [
    "display ip interface brief", "display interface brief", "display ip routing-table",
    "display arp", "display vlan", "display lldp neighbor brief",
    "display ospf peer", "display ospf interface", "display current-configuration",
]
PROMPT = re.compile(r"(?:^|\n)(<[^<>\r\n]{1,80}>|\[[^\[\]\r\n]{1,80}\])[ \t]*\Z")
VRP_VIEW_SUFFIX = re.compile(r"-(?:ospf-\d+(?:-area-[\w.]+)?|(?:GigabitEthernet|Ethernet|GE|LoopBack|Vlanif|Tunnel|Eth-Trunk)[\w/.-]*|interface[^\s]*)$", re.I)
MORE = re.compile(r"-{2,}\s*More\s*-{2,}", re.IGNORECASE)
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
AUTH = re.compile(r"(?:password|username|login|密码|用户名)\s*[:：]\s*$", re.IGNORECASE)
MAX_OUTPUT = 96_000


class ConsoleError(ValueError):
    pass


def validate_devices(settings):
    devices = settings.get("devices") if isinstance(settings, dict) else None
    if not isinstance(devices, dict) or not 1 <= len(devices) <= 16:
        raise ConsoleError("请配置 1 至 16 台设备的控制台地址。")
    normalized, aliases = {}, set()
    for name, spec in devices.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,24}", name):
            raise ConsoleError("设备名称请使用字母开头的字母、数字或下划线，例如 R1。")
        if name.lower() in aliases:
            raise ConsoleError("设备名称不能仅大小写不同。")
        aliases.add(name.lower())
        if not isinstance(spec, dict):
            raise ConsoleError("设备配置必须包含 host 和 port。")
        host, port = spec.get("host"), spec.get("port")
        if not isinstance(host, str) or not host or len(host) > 253 or any(c.isspace() for c in host):
            raise ConsoleError("请填写实际控制台主机地址。")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConsoleError("控制台端口必须是 1 至 65535 的整数。")
        commands = spec.get("commands", DEFAULT_COMMANDS)
        if not isinstance(commands, list) or not commands or len(commands) > 30 or any(
                not isinstance(cmd, str) or cmd != cmd.strip() or not re.fullmatch(
                    r"display [A-Za-z0-9][A-Za-z0-9 _./:-]{0,190}", cmd) for cmd in commands):
            raise ConsoleError("请配置单条 display 检查命令，例如 display ip interface brief。")
        destinations = spec.get("ping_targets", [])
        if not isinstance(destinations, list) or len(destinations) > 30:
            raise ConsoleError("每台设备最多配置 30 个实验 Ping 目标。")
        try:
            if any(not isinstance(address, str) for address in destinations):
                raise ValueError()
            addresses = [IPv4Address(address) for address in destinations]
            if any(address.is_unspecified or address.is_multicast or int(address) == 0xffffffff for address in addresses):
                raise ValueError()
        except ValueError:
            raise ConsoleError("请使用明确的单播 IPv4 地址作为实验 Ping 目标。") from None
        normalized[name] = {"host": host, "port": port, "commands": list(dict.fromkeys(commands))}
        if spec.get("verify_prompt") is True:
            normalized[name]["verify_prompt"] = True
        if addresses:
            normalized[name]["ping_targets"] = list(dict.fromkeys(map(str, addresses)))
    return normalized


def ensp_console_ports(path):
    """Read the local console addresses saved by eNSP for an explicitly selected lab."""
    try:
        with path.open("rb") as topology:
            raw = topology.read(2_000_001)
    except OSError:
        raise ConsoleError("无法读取 eNSP 拓扑，请选择用 eNSP 保存的 .topo 文件。") from None
    return ports_from_ensp_topology(parse_ensp_topology(raw))


def parse_ensp_topology(raw):
    if len(raw) > 2_000_000:
        raise ConsoleError("eNSP 拓扑文件过大，请选择当前实验的 .topo 文件。")
    try:
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        xml = raw.decode(encoding)
        if "<!DOCTYPE" in xml:
            raise ConsoleError("eNSP 拓扑文件格式不受支持，请在 eNSP 中重新保存。")
        root = ElementTree.fromstring(xml)
    except (UnicodeError, ElementTree.ParseError):
        raise ConsoleError("无法读取 eNSP 拓扑，请选择用 eNSP 保存的 .topo 文件。") from None
    if root.tag != "topo":
        raise ConsoleError("请选择 eNSP 保存的 .topo 文件。")
    return root


def ports_from_ensp_topology(root):
    devices, ports = {}, set()
    for node in root.findall("./devices/dev"):
        name, port = node.get("name", ""), node.get("com_port", "")
        if not port or port == "0":
            continue
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ConsoleError(f"{name} 的控制台端口无效，请在 eNSP 中重新保存拓扑。")
        number = int(port)
        if name in devices or number in ports:
            raise ConsoleError(f"拓扑中的设备名称或控制台端口重复，请核对 {name}。")
        ports.add(number)
        devices[name] = {"host": "127.0.0.1", "port": number, "verify_prompt": True}
    if not devices:
        raise ConsoleError("拓扑中没有已保存的设备控制台端口，请在 eNSP 中启动设备并保存拓扑。")
    return validate_devices({"devices": devices})


def load_devices(path):
    try:
        return validate_devices(json.loads(Path(path).read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ConsoleError("无法读取设备配置，请先运行 scripts/connect_lab.py --setup。") from None


class TelnetStream:
    """Parse fragmented IAC commands and pass only terminal data to the reader."""
    def __init__(self, send):
        self.send, self.mode = send, "data"
        self.remote, self.local = set(), set()

    def negotiate(self, command, option):
        # Echo and suppress-go-ahead are sufficient for a noninteractive console.
        # Acknowledge state changes only, avoiding positive negotiation loops.
        if command == 251:  # WILL
            if option in {1, 3}:
                if option not in self.remote:
                    self.remote.add(option)
                    self.send(bytes((255, 253, option)))
            else:
                self.send(bytes((255, 254, option)))
        elif command == 253:  # DO
            if option == 3:
                if option not in self.local:
                    self.local.add(option)
                    self.send(bytes((255, 251, option)))
            else:
                self.send(bytes((255, 252, option)))
        elif command == 252 and option in self.remote:  # WONT
            self.remote.remove(option)
            self.send(bytes((255, 254, option)))
        elif command == 254 and option in self.local:  # DONT
            self.local.remove(option)
            self.send(bytes((255, 252, option)))

    def feed(self, raw):
        data = bytearray()
        for value in raw:
            if self.mode == "data":
                if value == 255:
                    self.mode = "iac"
                else:
                    data.append(value)
            elif self.mode == "iac":
                if value == 255:
                    data.append(value)
                    self.mode = "data"
                elif value in {251, 252, 253, 254}:
                    self.mode = value
                else:
                    self.mode = "sub" if value == 250 else "data"
            elif self.mode == "sub":
                if value == 255:
                    self.mode = "sub_iac"
            elif self.mode == "sub_iac":
                self.mode = "data" if value == 240 else "sub"
            else:
                self.negotiate(self.mode, value)
                self.mode = "data"
        return bytes(data)


def terminal_text(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gb18030", errors="replace")
    return clean_terminal_text(text)


def clean_terminal_text(text):
    text = ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "").replace("\x00", "").replace("\x07", "")
    output = []
    for char in text:
        if char == "\b":
            if output and output[-1] != "\n":
                output.pop()
        else:
            output.append(char)
    return "".join(output)


def _read_prompt(connection, stream, deadline, *, prompt=None):
    output, awakened, last_page = bytearray(), False, -1
    while time.monotonic() < deadline:
        connection.settimeout(min(.25, max(.001, deadline - time.monotonic())))
        try:
            raw = connection.recv(4096)
        except socket.timeout:
            if prompt is None and not awakened:
                connection.sendall(b"\r\n")
                awakened = True
            continue
        if not raw:
            raise ConsoleError("控制台在返回完整输出前已关闭，请检查设备状态。")
        output.extend(stream.feed(raw))
        if len(output) > MAX_OUTPUT:
            raise ConsoleError("设备输出超过本次采集大小，请选择范围更小的 display 命令。")
        text = terminal_text(output)
        if prompt is None and AUTH.search(text):
            raise ConsoleError("控制台正在等待登录或首次密码设置，请先在模拟器中完成操作并进入设备命令提示符。")
        found = PROMPT.search(text)
        if found and found[1] != "[Y/N]" and (prompt is None or found[1] == prompt):
            return text, found
        pages = list(MORE.finditer(text))
        page = pages[-1] if pages else None
        if prompt is not None and page and not text[page.end():].strip() and last_page != page.start():
            connection.sendall(b" ")
            last_page = page.start()
    raise ConsoleError("等待设备命令提示符超时，请确认设备已启动且控制台可用。")


def read_command(device, command, *, timeout=18, target=None, lab_devices=()):
    if command not in device["commands"]:
        raise ConsoleError("本台设备未开放这个检查命令。")
    return _read_console(device, command, timeout=timeout, target=target, lab_devices=lab_devices)


def ping_commands(device):
    return ["ping -c 5 " + address for address in device.get("ping_targets", [])]


def probe_connectivity(device, command, *, target=None, lab_devices=()):
    if command not in ping_commands(device):
        raise ConsoleError("请选择本台设备已配置的实验 Ping 目标。")
    return _read_console(device, command, timeout=18, target=target, lab_devices=lab_devices)


def _read_console(device, command, *, timeout, target, lab_devices):
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((device["host"], device["port"]), timeout=timeout) as connection:
            stream = TelnetStream(connection.sendall)
            _, initial = _read_prompt(connection, stream, deadline)
            prompt = initial[1]
            name = prompt[1:-1]
            if prompt.startswith("[") and (suffix := VRP_VIEW_SUFFIX.search(name)):
                name = name[:suffix.start()]
            actual = next((alias for alias in lab_devices if alias.casefold() == name.casefold()), None)
            if target and device.get("verify_prompt") and target.casefold() != name.casefold():
                raise ConsoleError(f"拓扑中的 {target} 当前显示为 {name}，请核对 eNSP 设备名和控制台端口。")
            if target and actual and actual != target:
                raise ConsoleError(f"配置为 {target} 的端口实际显示 {actual}，请核对设备与控制台端口。")
            connection.sendall(command.encode("ascii") + b"\r\n")
            # eNSP can send leftover prompts from an earlier console session before the reply.
            echo = {"", prompt, command, prompt + command}
            body = ""
            while not body:
                text, final = _read_prompt(connection, stream, deadline, prompt=prompt)
                lines = MORE.sub("", text[:final.start()]).splitlines()
                for index, line in enumerate(lines):
                    if line.strip() not in echo:
                        body = "\n".join(lines[index:]).strip()
                        break
    except OSError:
        raise ConsoleError("无法读取控制台，请检查设备是否启动，以及控制台地址和端口是否正确。") from None
    if re.search(r"(?:^|\n)\s*(?:Error:|%\s*(?:Invalid|Unknown|Unrecognized))", body, re.IGNORECASE):
        raise ConsoleError("设备拒绝了这条检查命令，请确认当前设备型号和命令是否适用。")
    return body
