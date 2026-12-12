"""仅本机使用的设备身份与同步水位。持有状态锁期间不访问数据库或视图。"""
import json
import os
from pathlib import Path
import uuid

from .config import project_path
from .db import file_lock
from .models import HubError, compact, invalid, is_uuid4


class LocalState:
    def __init__(self, root):
        directory = project_path(Path(root) / "data")
        self.path = project_path(directory / "local_state.json")
        self.lock = project_path(directory / "local_state.lock")

    def read(self):
        return self.update()

    def update(self, **changes):
        defaults = dict(cloud_dir=None, base_snapshot_id=None, synced_change_seq=None,
                        synced_platforms_hash=None, path_to_scope={}, dir_hints={}, last_push=None,
                        last_auto_push_at=None, last_auto_skip_reason=None, catalog_sources=[])
        if changes.keys() - defaults.keys():
            invalid("未知的本机状态字段或试图修改设备标识")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock):
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                saved = {"device_id": str(uuid.uuid4())}
            except (UnicodeError, ValueError) as exc:
                raise HubError("INVALID_STATE", "无法解析本机状态，已保留原文件") from exc
            if not isinstance(saved, dict) or not is_uuid4(saved.get("device_id")):
                raise HubError("INVALID_STATE", "本机设备标识无效，已保留原文件")
            state = defaults | saved | changes
            if state != saved:
                temp = self.path.with_name(f".local_state.{uuid.uuid4().hex}.tmp")
                try:
                    with temp.open("xb") as stream:
                        stream.write(compact(state).encode("utf-8"))
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, self.path)
                finally:
                    temp.unlink(missing_ok=True)
            return state
