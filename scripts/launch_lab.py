"""Windows protocol entry point for launching a classroom task from the website."""
from pathlib import Path
import re
from subprocess import list2cmdline
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from labagent.project_binding import task_code
from scripts.connect_lab import main as connect


PROTOCOL = "labagent-study"
REGISTRY_PATH = rf"Software\Classes\{PROTOCOL}"


def register(action):
    if sys.platform != "win32":
        raise ValueError("从网页启动的助手注册适用于 Windows。")
    import winreg

    command = list2cmdline([sys.executable, "-B", str(Path(__file__).resolve()), "--uri"]) + ' "%1"'
    command_key = REGISTRY_PATH + r"\shell\open\command"
    if action != "--install":
        try:
            if action == "--status":
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_PATH) as key:
                    winreg.QueryValueEx(key, "URL Protocol")
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, command_key) as key:
                if winreg.QueryValueEx(key, "")[0] != command:
                    raise ValueError("网页入口指向另一份连接助手。请从原安装目录注销，或从当前目录重新安装来切换。")
        except FileNotFoundError:
            if action == "--status":
                raise ValueError("网页启动入口尚未注册。请运行 install-helper.cmd，或使用 start-lab.cmd --task 课堂任务码。") from None
            return
        if action == "--uninstall":
            for path in (command_key, REGISTRY_PATH + r"\shell\open", REGISTRY_PATH + r"\shell", REGISTRY_PATH):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY_PATH) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:LabAgent Classroom Assistant")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, command_key) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    try:
        registration_messages = {
            "--install": "已注册网页启动入口。请在课堂任务页点击「开始实验」。",
            "--uninstall": "已注销网页启动入口。",
            "--status": "网页启动入口已注册到当前连接助手。",
        }
        if len(args) == 1 and args[0] in registration_messages:
            try:
                register(args[0])
            except PermissionError:
                raise ValueError("Windows 拒绝访问当前用户的网页入口设置。可以运行 start-lab.cmd --task 课堂任务码，直接打开授权页。") from None
            print(registration_messages[args[0]])
            return 0
        if len(args) != 2 or args[0] != "--uri":
            raise ValueError("请从课堂页打开连接助手，或运行 install-helper.cmd 进行注册。")
        match = re.fullmatch(r"labagent-study://start/?\?task=(practice|[a-zA-Z0-9]{10})", args[1])
        if match is None:
            raise ValueError("无法识别课堂启动链接。")
        return connect(["--authorize", "--auto-project", "--task", task_code(match[1])])
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
