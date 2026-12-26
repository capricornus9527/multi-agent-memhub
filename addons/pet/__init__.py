"""忆桥 MemoBridge 可选桌宠的轻量公共入口。"""
from .protocol import (
    INTERACTION_SCRIPTS, SUPPORTED_STATES, PetState, append_event, is_enabled,
    read_config_readonly, read_state_readonly, record_mcp_activity, set_enabled,
)

__version__ = "0.1.0"
__all__ = (
    "__version__", "PetState", "SUPPORTED_STATES", "INTERACTION_SCRIPTS",
    "is_enabled", "read_config_readonly", "read_state_readonly", "append_event",
    "record_mcp_activity", "set_enabled", "collect_snapshot",
)


def collect_snapshot(root, **options):
    from .collectors import collect_snapshot as collect
    return collect(root, **options)
