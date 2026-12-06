"""Text handling shared by the website and the local lab connector."""
from datetime import datetime, timezone
import re

SENSITIVE = re.compile(r"authentication|password|passwd|cipher|community|secret|pre-shared|api[_-]?key|authorization|bearer|sk-[a-z0-9]{12,}|BEGIN.*PRIVATE KEY", re.I)
REDACTED_LINE = "[敏感内容已省略]"
VOLATILE = re.compile(r"\b(?:uptime|dead timer due in|retrans timer|adjacency timer|hello timer|neighbor is up for)\b[^,]*", re.I)
PING_STAT = re.compile(r"packet(?:\(s\)|s)?\s+(?:transmitted|received|loss)", re.I)


def safe_line(text):
    return REDACTED_LINE if SENSITIVE.search(text) else text


def safe_text(text):
    return "\n".join(safe_line(line) for line in text.splitlines())


def observation_header(device, command, observed_at):
    return f"设备：{device}\n命令：{command}\n采集时间：{observed_at}\n"


def observation_material(tool, observed):
    device, command = observed["device"], observed["command"]
    slug = re.sub(r"[^\w-]+", "_", command)[:35]
    name = f"MCP-{device}-{tool}-{slug}.log"[:120]
    observed_at = datetime.now(timezone.utc).isoformat()
    text = observation_header(device, command, observed_at) + safe_text(observed["text"])
    return name, text, observed_at


def observation_state(command, text):
    if command.startswith("ping ") and (stats := tuple(line.strip() for line in text.splitlines() if PING_STAT.search(line))):
        return stats
    return tuple(" ".join(VOLATILE.sub("", line).split()) for line in text.splitlines() if line.strip())
