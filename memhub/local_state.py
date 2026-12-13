"""仅本机使用的设备身份、同步水位和资料来源。持有状态锁期间不访问数据库或视图。"""
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlsplit
import uuid

from .config import project_path
from .db import file_lock
from .models import HubError, compact, invalid, is_uuid4, line
from .scope import find_memhub_config, is_reserved_scope, normalize_workspace_path

SOURCE_TYPES = ("jupyter", "zotero", "project_docs", "office_folder")


def valid_zotero_url(url):
    # 不接受隐式端口、用户信息、片段、反斜杠或会被 URL 解析器忽略的控制字符。
    match = isinstance(url, str) and re.fullmatch(
        r"http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})/[^\\#\s\x00-\x1f\x7f]*", url)
    if not match or not 0 < int(match[1]) <= 65535:
        return False
    private = {"key", "apikey", "zoteroapikey", "token", "accesstoken", "authorization", "password"}
    return not any(re.sub(r"[-_]", "", k.casefold()) in private
                   for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True))


def _valid_sources(sources):
    if not isinstance(sources, list):
        return False
    ids = set()
    for item in sources:
        if (not isinstance(item, dict) or not is_uuid4(item.get("id")) or item["id"] in ids
                or item.get("source_type") not in SOURCE_TYPES or not isinstance(item.get("label"), str)):
            return False
        ids.add(item["id"])
        path, url = item.get("path"), item.get("api_url")
        if url is not None:
            if path is not None or item["source_type"] != "zotero" or not valid_zotero_url(url):
                return False
        elif (not isinstance(path, str) or "\0" in path or not Path(path).is_absolute()
              or Path(path).name.casefold() == "zotero.sqlite"):
            return False
    return True


def _defaults():
    return dict(cloud_dir=None, base_snapshot_id=None, synced_change_seq=None,
                synced_platforms_hash=None, path_to_scope={}, dir_hints={}, last_push=None,
                last_auto_push_at=None, last_auto_skip_reason=None, catalog_sources=[],
                host_roots={}, host_only_overrides=[])


class LocalState:
    def __init__(self, root, *, layouts=None):
        self.layouts = layouts
        directory = project_path(Path(root) / "data")
        self.path = project_path(directory / "local_state.json")
        self.lock = project_path(directory / "local_state.lock")

    def read(self):
        return self.update()

    def _validate_prompts(self, state):
        # 只校验形状。目录可能暂时离线，不能让只读查询依赖它。
        from .prompts import HOST_LAYOUTS, validate_host_roots_shape, validate_overrides_shape

        layouts = HOST_LAYOUTS if self.layouts is None else self.layouts
        if "host_roots" in state:
            state["host_roots"] = validate_host_roots_shape(state["host_roots"], layouts=layouts)
        if "host_only_overrides" in state:
            state["host_only_overrides"] = validate_overrides_shape(state["host_only_overrides"])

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
                or not _valid_sources(saved.get("catalog_sources", []))):
            raise HubError("INVALID_STATE", "本机映射或目录来源格式无效，已保留原文件")
        try:
            self._validate_prompts(saved)
        except HubError as exc:
            raise HubError("INVALID_STATE", "本机宿主配置无效，已保留原文件") from exc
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

    def edit_catalog_sources(self, edit):
        return self._update({}, field="catalog_sources", transform=edit)["catalog_sources"]

    def edit_host_roots(self, edit):
        return self._update({}, field="host_roots", transform=edit)["host_roots"]

    def edit_host_only_overrides(self, edit):
        return self._update({}, field="host_only_overrides", transform=edit)["host_only_overrides"]

    def _update(self, changes, edit=None, *, field=None, transform=None):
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
            if transform is not None:
                state[field] = transform(state[field].copy())
            self._validate_prompts(state)
            if not _valid_sources(state["catalog_sources"]):
                invalid("目录来源格式无效")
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
