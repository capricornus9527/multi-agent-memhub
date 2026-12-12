"""仅本机使用的设备身份与同步水位。持有状态锁期间不访问数据库或视图。"""
import json
import os
from pathlib import Path
import uuid

from .config import project_path
from .db import file_lock
from .models import HubError, compact, invalid, is_uuid4, line
from .scope import find_memhub_config, is_reserved_scope, normalize_workspace_path


def _defaults():
    return dict(cloud_dir=None, base_snapshot_id=None, synced_change_seq=None,
                synced_platforms_hash=None, path_to_scope={}, dir_hints={}, last_push=None,
                last_auto_push_at=None, last_auto_skip_reason=None, catalog_sources=[])


class LocalState:
    def __init__(self, root):
        directory = project_path(Path(root) / "data")
        self.path = project_path(directory / "local_state.json")
        self.lock = project_path(directory / "local_state.lock")

    def read(self):
        return self.update()

    def _load(self):
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError) as exc:
            raise HubError("INVALID_STATE", "无法解析本机状态，已保留原文件") from exc
        if not isinstance(saved, dict) or not is_uuid4(saved.get("device_id")):
            raise HubError("INVALID_STATE", "本机设备标识无效，已保留原文件")
        mapping = saved.get("path_to_scope", {})
        hints = saved.get("dir_hints", {})
        if (not isinstance(mapping, dict)
                or not all(isinstance(p, str) and isinstance(s, str) for p, s in mapping.items())
                or not isinstance(hints, dict)
                or not all(isinstance(s, str) and isinstance(paths, list)
                           and all(isinstance(p, str) for p in paths) for s, paths in hints.items())
                or not isinstance(saved.get("catalog_sources", []), list)):
            raise HubError("INVALID_STATE", "本机映射或目录来源格式无效，已保留原文件")
        return saved

    def read_readonly(self):
        # 写者用同目录原子替换，读者无需创建锁或分配设备标识。
        return _defaults() | self._load()

    def record_scope_binding(self, workspace_path, scope, *, expected=None):
        path = normalize_workspace_path(workspace_path)
        scope = line(scope, "scope")
        if not path or is_reserved_scope(scope):
            return self.read_readonly()

        def bind(mapping, hints):
            old = mapping.get(path)
            if expected is not None:
                prior, config = expected
                if old not in (prior, scope) or find_memhub_config(path)[0] not in (config, scope):
                    return False
            if old and old != scope and old in hints:
                hints[old] = [p for p in hints[old] if p != path]
                if not hints[old]:
                    del hints[old]
            mapping[path] = scope
            if path not in hints.setdefault(scope, []):
                hints[scope].append(path)

        return self._update({}, bind)

    def remap_scope(self, source_scope, target_scope):
        source = line(source_scope, "source_scope")
        target = line(target_scope, "target_scope")
        if is_reserved_scope(source) or source == target:
            return self.read_readonly()

        def remap(mapping, hints):
            paths = hints.pop(source, [])
            reserved = is_reserved_scope(target)
            for path, scope in list(mapping.items()):
                if scope == source:
                    if reserved:
                        del mapping[path]
                    else:
                        mapping[path] = target
                        paths.append(path)
            if paths and not reserved:
                hints[target] = list(dict.fromkeys(hints.get(target, []) + paths))

        return self._update({}, remap)

    def update(self, **changes):
        if changes.keys() - _defaults().keys():
            invalid("未知的本机状态字段或试图修改设备标识")
        return self._update(changes)

    def _update(self, changes, edit=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock):
            saved = self._load()
            state = _defaults() | saved | changes
            if not saved:
                state["device_id"] = str(uuid.uuid4())
            if edit:
                state["path_to_scope"] = dict(state["path_to_scope"])
                state["dir_hints"] = {s: list(paths) for s, paths in state["dir_hints"].items()}
                if edit(state["path_to_scope"], state["dir_hints"]) is False:
                    return state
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
