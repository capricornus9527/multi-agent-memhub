from pathlib import Path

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


def generate(root=ROOT, *, platform_ids=None, all_platforms=False) -> dict:
    from .platforms import generate_configs
    return generate_configs(root, platform_ids=platform_ids, all_platforms=all_platforms)
