from pathlib import Path
import json

from .models import HubError

def _strip_extended(path: Path) -> Path:
    text = str(path)
    if text.startswith("\\\\?\\") and not text.startswith("\\\\?\\UNC\\"):
        return Path(text[4:])
    return path


ROOT = _strip_extended(Path(__file__).resolve().parent.parent)
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
ENTRY = ROOT / "hub.py"
WAL_LIMIT = 16 * 1024**2
LOCK_TIMEOUT = 20.0


def project_path(path):
    resolved = _strip_extended(Path(path).resolve())
    if not resolved.is_relative_to(ROOT):
        raise HubError("INVALID_ARGUMENT", "路径必须位于项目内")
    return resolved


def generate(root=ROOT) -> dict:
    directory = project_path(root / "integrations")
    directory.mkdir(parents=True, exist_ok=True)
    # Windows 盘符统一小写，JSON 和 TOML 均以基本字符串转义反斜线。
    command = str(PYTHON)
    command = command[:1].lower() + command[1:]
    script = str(ENTRY)
    args = ["-B", "-u", "-X", "utf8", script[:1].lower() + script[1:], "mcp"]

    def server(agent):
        return {"command": command, "args": [*args, "--agent", agent]}

    ag = project_path(directory / "antigravity.json")
    codex = project_path(directory / "codex.toml")
    ag.write_text(json.dumps({"mcpServers": {"memhub": server("antigravity")}},
                             indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    codex.write_text("[mcp_servers.memhub]\n" + "".join(
        f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in server("codex").items()
    ), encoding="utf-8")
    return {"files": [str(ag), str(codex)]}
