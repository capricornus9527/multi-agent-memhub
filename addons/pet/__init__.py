"""忆桥 MemoBridge 可选桌宠的轻量公共入口。"""
from .protocol import (
    INTERACTION_SCRIPTS, SUPPORTED_STATES, PetState, append_event, is_enabled,
    read_config_readonly, read_state_readonly, record_mcp_activity, set_enabled,
)

try:
    from .version import VERSION as __version__
except (ImportError, SyntaxError):
    __version__ = None  # 内置模式由核心读取版本声明并报告 broken。

__all__ = (
    "__version__", "PetState", "SUPPORTED_STATES", "INTERACTION_SCRIPTS",
    "is_enabled", "read_config_readonly", "read_state_readonly", "append_event",
    "record_mcp_activity", "set_enabled", "collect_snapshot",
)


def collect_snapshot(root, **options):
    from .collectors import collect_snapshot as collect
    return collect(root, **options)
