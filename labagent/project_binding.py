"""Remember which local experiment a student approved for a classroom task."""
import json
from hashlib import sha256
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


def task_code(code):
    if isinstance(code, str) and code.casefold() == "practice":
        return "practice"
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9]{10}", code):
        return code.upper()
    return None


def find_project(root, site, task):
    code = task_code(task)
    if code:
        record = _project_file(root, site, code)
        try:
            saved = json.loads(record.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("site") == site:
                directory = Path(saved["workspace"]) if saved.get("workspace") else None
                topology = Path(saved["topology"]) if saved.get("topology") else None
                if (directory or topology) and (not directory or directory.is_dir()) and (not topology or topology.is_file()):
                    return directory, topology
        except (OSError, ValueError, TypeError):
            pass
    bundled = [file for file in root.glob("*.topo") if file.is_file() and not file.is_symlink()]
    return (None, bundled[0]) if len(bundled) == 1 else (None, None)


def _project_file(root, site, code):
    site_key = sha256(site.encode("utf-8")).hexdigest()[:16]
    return root / "runtime" / f"project-{site_key}-{code}.json"


def remember_project(root, site, task, directory, topology):
    code = task_code(task)
    if code is None:
        return
    runtime = root / "runtime"
    runtime.mkdir(exist_ok=True)
    saved = {"site": site, "workspace": str(directory.resolve()) if directory else "",
             "topology": str(topology.resolve()) if topology else ""}
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=runtime, suffix=".json", delete=False) as file:
            temporary = Path(file.name)
            json.dump(saved, file, ensure_ascii=False)
        temporary.replace(_project_file(root, site, code))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def select_topology():
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        raise ValueError("请将实验的 .topo 文件拖到 start-lab.cmd，完成一次本机项目授权。") from None
    try:
        window = tk.Tk()
        window.withdraw()
        try:
            path = filedialog.askopenfilename(parent=window, title="选择此课堂任务对应的 eNSP 拓扑",
                                               filetypes=[("eNSP 拓扑", "*.topo")])
        finally:
            window.destroy()
    except tk.TclError:
        raise ValueError("无法打开文件选择器，请将实验的 .topo 文件拖到 start-lab.cmd。") from None
    return Path(path) if path else None
