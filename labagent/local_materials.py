"""Read selected experiment files through the local connector's observation tools."""
import os
from pathlib import Path
import re
import stat

from .device_console import parse_ensp_topology, ports_from_ensp_topology
from .observation_text import LOCAL_FILE_TOOL, safe_text


EXTENSIONS = {".cfg", ".conf", ".log", ".md", ".topo", ".txt"}
FILE_NAME = re.compile(r"\w[\w .()\-]{0,118}")


def _regular_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class LocalMaterials:
    def __init__(self, directory, *, filename=None):
        self.directory = Path(directory).resolve(strict=True)
        if not self.directory.is_dir():
            raise ValueError("请选择存放实验材料的本机目录。")
        self.files = {}
        entries = [self.directory / filename] if filename else sorted(self.directory.iterdir())
        for path in entries:
            if not FILE_NAME.fullmatch(path.name) or path.suffix.casefold() not in EXTENSIONS:
                continue
            try:
                if _regular_file(path.lstat()):
                    self.files[path.name] = path
            except FileNotFoundError:
                continue
        if not 1 <= len(self.files) <= 30:
            raise ValueError("请选择直接包含 1 至 30 份配置、日志或拓扑的实验目录。")

    def tool(self):
        return {"type": "function", "function": {"name": LOCAL_FILE_TOOL,
            "description": "读取已授权实验目录中的一份配置、日志或拓扑文件",
            "parameters": {"type": "object", "properties": {
                "file": {"type": "string", "enum": list(self.files)}},
                "required": ["file"], "additionalProperties": False}}}

    def _read(self, name):
        if not isinstance(name, str) or name not in self.files:
            raise ValueError("请选择当前已授权的实验文件。")
        path = self.files[name]
        limit = 2_000_000 if path.suffix.casefold() == ".topo" else 64_000
        try:
            before = path.lstat()
            if path.parent.resolve(strict=True) != self.directory or not _regular_file(before):
                raise ValueError("实验文件的位置已变化，请重新授权目录。")
            with path.open("rb") as file:
                current = os.fstat(file.fileno())
                if not os.path.samestat(before, current) or not _regular_file(current):
                    raise ValueError("实验文件的位置已变化，请重新授权目录。")
                raw = file.read(limit + 1)
        except OSError:
            raise ValueError("实验文件暂时无法读取，请确认文件仍在原目录。") from None
        if not raw or len(raw) > limit:
            raise ValueError("实验文件为空或超出读取大小。")
        return raw

    def single_topology(self):
        topologies = [path for path in self.files.values() if path.suffix.casefold() == ".topo"]
        return topologies[0] if len(topologies) == 1 else None

    def console_ports(self):
        path = self.single_topology()
        return ports_from_ensp_topology(parse_ensp_topology(self._read(path.name))) if path else None

    def execute(self, arguments):
        if not isinstance(arguments, dict) or set(arguments) != {"file"}:
            raise ValueError("请选择当前已授权的实验文件。")
        name = arguments["file"]
        raw = self._read(name)
        if name.casefold().endswith(".topo"):
            root = parse_ensp_topology(raw)
            names = {node.get("id"): node.get("name") for node in root.findall("./devices/dev")
                     if node.get("id") and re.fullmatch(r"[^\W\d][\w.-]{0,39}", node.get("name", ""))}
            lines = [f"设备：{label}" for label in dict.fromkeys(names.values())]
            for line in root.findall("./lines/line"):
                left, right = names.get(line.get("srcDeviceID")), names.get(line.get("destDeviceID"))
                if left and right and left != right:
                    lines.append(f"{left} -- {right}")
            text = "\n".join(lines)
        else:
            try:
                encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                text = raw.decode(encoding)
            except UnicodeError:
                try:
                    text = raw.decode("gb18030")
                except UnicodeError:
                    raise ValueError("实验材料须为可读取的文本文件。") from None
        if "\0" in text or not text.strip() or len(text.encode("utf-8")) > 80_000:
            raise ValueError("实验材料没有可用文本，或解析后的内容过大。")
        return {"device": "local_workspace", "command": name, "text": safe_text(text)}
