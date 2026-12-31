"""仅本机使用的设备身份、同步水位和资料来源。持有状态锁期间不访问数据库或视图。"""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
from types import MappingProxyType
from urllib.parse import parse_qsl, urlsplit
import uuid

from .config import data_path
from .db import file_lock
from .models import HubError, compact, expiration, invalid, is_uuid4, line, now
from .scope import (binding_context, find_memhub_config, is_reserved_scope, normalize_workspace_path,
                    project_path_key, validate_project_path)

SOURCE_TYPES = ("jupyter", "zotero", "project_docs", "office_folder")
_UNSET = object()


def unique_keys(pairs):
    """配置的任一层级出现重复键时，不能用后一份值静默覆盖前者。"""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复配置键")
    return obj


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
        # 老版来源不含授权字段。新版对象绑定必须完整，不能把损坏的身份当作未登记。
        if item.get("mode", "bound") not in ("bound", "path_only"):
            return False
        if item.get("mode") == "bound":
            identity = item.get("directory_id")
            watermark = item.get("binding_watermark", 0)
            if (not isinstance(identity, list) or len(identity) != 2
                    or not all(isinstance(v, str) and v.isdecimal() for v in identity)
                    or type(watermark) is not int or watermark < 0
                    or not {"scope", "binding_path", "binding_revision"} <= item.keys()
                    or (item["scope"] is None) != (item["binding_path"] is None)
                    or item["scope"] is not None and not isinstance(item["scope"], str)
                    or item["binding_path"] is not None and not isinstance(item["binding_path"], str)
                    or item["binding_revision"] is not None and not is_uuid4(item["binding_revision"])):
                return False
        elif {"directory_id", "scope", "binding_path", "binding_revision", "binding_watermark"} & item.keys():
            return False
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
                host_roots={}, host_only_overrides=[], project_prefs={}, primary_workspace={},
                scan_roots=[], ignored_dirs=[], web_briefs={})


def _validate_projects(state):
    primary = state.get("primary_workspace", {})
    if not isinstance(primary, dict) or any(
            line(scope, "scope") != scope or is_reserved_scope(scope)
            or path is not None and project_path_key(path) != path for scope, path in primary.items()):
        invalid("主目录登记无效")
    prefs = state.get("project_prefs", {})
    if not isinstance(prefs, dict):
        invalid("项目偏好须为对象")
    for scope, item in prefs.items():
        if (line(scope, "scope") != scope or is_reserved_scope(scope) or not isinstance(item, dict)
                or item.keys() != {"archived_at", "pinned", "origin_dir_name"}
                or type(item["pinned"]) is not bool or not isinstance(item["origin_dir_name"], str)
                or not (item["archived_at"] is None or isinstance(item["archived_at"], str))):
            invalid("项目偏好格式无效")
    for key in ("scan_roots", "ignored_dirs"):
        paths = state.get(key, [])
        if not isinstance(paths, list) or not all(isinstance(p, str) and p and "\0" not in p for p in paths):
            invalid(f"{key} 须为路径列表")
        if key == "ignored_dirs" and any(project_path_key(p) != p for p in paths):
            invalid("忽略目录须为规范路径")
    if "_project_clock" in state:
        try:
            if datetime.fromisoformat(state["_project_clock"]).tzinfo is None:
                invalid("项目时钟须带时区")
        except (ValueError, TypeError):
            invalid("项目时钟无效")


def _validate_binding_history(history, mapping, revisions):
    if not isinstance(history, dict):
        invalid("目录绑定历史无效")
    for path, events in history.items():
        if not isinstance(events, list) or not events:
            invalid("目录绑定历史为空")
        previous = None
        for i, item in enumerate(events):
            if (not isinstance(item, dict) or item.keys() != {"scope", "revision", "effective_at"}
                    or not isinstance(item["scope"], str)):
                invalid("目录绑定历史缺少字段")
            stamp = item["effective_at"]
            if i == 0 and stamp is None and item["revision"] is None:
                continue  # 没有修订号的旧映射仅作曾经绑定过的依据。
            if not is_uuid4(item["revision"]) or (stamp is None and i):
                invalid("目录绑定代次无效")
            if stamp is not None and (expiration(stamp) != stamp or previous and previous >= stamp):
                invalid("目录绑定时间无效")
            previous = stamp
        if path in mapping and (events[-1]["scope"] != mapping[path] or events[-1]["revision"] != revisions.get(path)):
            invalid("当前目录绑定与历史不符")


def project_stamp(state):
    # 单一高水位跨进程保留，恢复或移出后仍可抵抗系统时间回拨。无逐项撤销历史。
    stamp = now()
    previous = state.get("_project_clock")
    if previous and previous >= stamp:
        stamp = (datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat(
            timespec="microseconds").replace("+00:00", "Z")
    return stamp


def _binding_paths(state):
    # 旧文件的正反向索引可能不完整，保留两侧路径，按项目一次分组。
    paths = {s: dict.fromkeys(items) for s, items in state["dir_hints"].items()}
    for path, scope in state["path_to_scope"].items():
        paths.setdefault(scope, {})[path] = None
    return {s: tuple(items) for s, items in paths.items()}


def project_binding(state, scope):
    paths = state["paths_by_scope"].get(scope, ())
    unique = (len(paths) == 1 and paths[0] in state["dir_hints"].get(scope, ())
              and state["path_to_scope"].get(paths[0]) == scope)
    return dict(paths=list(paths), workspace_path=paths[0] if unique else None)


def _preference():
    return dict(archived_at=None, pinned=False, origin_dir_name="")


class LocalState:
    def __init__(self, root, *, layouts=None, paths=None):
        self.paths = paths
        self.layouts = layouts
        directory = data_path(root, "data")
        self.path = data_path(directory, "local_state.json")
        self.lock = data_path(directory, "local_state.lock")

    def read(self):
        return self.update()

    def _validate_prompts(self, state):
        # 只校验形状。目录可能暂时离线，不能让只读查询依赖它。
        from .prompts import validate_host_roots_shape, validate_overrides_shape

        if "host_roots" in state:
            state["host_roots"] = validate_host_roots_shape(state["host_roots"], layouts=self.layouts)
        if "host_only_overrides" in state:
            state["host_only_overrides"] = validate_overrides_shape(state["host_only_overrides"])

    def _load(self):
        try:
            path = data_path(self.path.parent, self.path.name)
            saved = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError) as exc:
            raise HubError("INVALID_STATE", "无法解析本机状态，已保留原文件") from exc
        if not isinstance(saved, dict) or not is_uuid4(saved.get("device_id")):
            raise HubError("INVALID_STATE", "本机设备标识无效，已保留原文件")
        revisions = saved.get("binding_revisions", {})
        if not isinstance(revisions, dict) or not all(is_uuid4(v) for v in revisions.values()):
            raise HubError("INVALID_STATE", "目录绑定修订无效，已保留原文件")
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
            _validate_projects(saved)
            _validate_binding_history(saved.get("binding_history", {}), mapping, revisions)
        except HubError as exc:
            raise HubError("INVALID_STATE", "本机宿主或项目配置无效，已保留原文件") from exc
        return saved

    def read_readonly(self):
        # 写者用同目录原子替换，读者无需创建锁或分配设备标识。
        return _defaults() | self._load()

    def project_snapshot(self):
        """只读、无锁，嵌套容器也不可修改。偏好不代表项目仍存在。"""
        state = self.read_readonly()
        prefs = state["project_prefs"]
        # 首次绑定允许导入既有资料。目录复用后只接收可证明属于当前代次的新会话。
        cutoffs = {path: entries[-1]["effective_at"] for path, entries in state.get("binding_history", {}).items()
                   if len(entries) > 1 and path in state["path_to_scope"]}
        return MappingProxyType(dict(
            binding_cutoffs=MappingProxyType(cutoffs),
            archived_scopes=frozenset(s for s, p in prefs.items() if p["archived_at"] is not None),
            primary_workspace=MappingProxyType(state["primary_workspace"]),
            project_prefs=MappingProxyType({s: MappingProxyType(p) for s, p in prefs.items()}),
            path_to_scope=MappingProxyType(state["path_to_scope"]),
            binding_revisions=MappingProxyType(state.get("binding_revisions", {})),
            dir_hints=MappingProxyType({s: tuple(paths) for s, paths in state["dir_hints"].items()}),
            paths_by_scope=MappingProxyType(_binding_paths(state)),
            scan_roots=tuple(state["scan_roots"]), ignored_dirs=tuple(state["ignored_dirs"]),
            _project_clock=state.get("_project_clock")))

    def edit_projects(self, edit):
        """回调仅操作最新本机状态，返回 False 放弃所有改动。禁止进入 DB 或同步锁。"""
        return self._update({}, edit) is not None

    def update_project_prefs(self, scope, *, archived=_UNSET, pinned=_UNSET, expected_archived_at=None):
        scope = line(scope, "scope")
        if (is_reserved_scope(scope) or (archived is _UNSET and pinned is _UNSET)
                or any(v is not _UNSET and type(v) is not bool for v in (archived, pinned))
                or (expected_archived_at is not None and not isinstance(expected_archived_at, str))):
            invalid("项目或归档、置顶参数无效")

        def edit(state):
            pref = state["project_prefs"].setdefault(scope, _preference())
            if expected_archived_at is not None and pref["archived_at"] != expected_archived_at:
                return False
            if pinned is not _UNSET:
                pref["pinned"] = pinned
            if archived is True and pref["archived_at"] is None:
                pref["archived_at"] = state["_project_clock"] = project_stamp(state)
            elif archived is False:
                pref["archived_at"] = None

        result = self._update({}, edit)
        if result is None:
            return dict(scope=scope, status="skipped")
        return dict(scope=scope, status="ok", **result["project_prefs"][scope])

    def change_project_binding(self, scope, snapshot, *, old_path=None, path=None, context=None,
                               created_at=None, remove=False, unbind_all=False):
        """DB 阶段已结束。只对本次涉及的路径和项目做比较交换。"""
        def edit(state):
            mapping, hints, prefs = state["path_to_scope"], state["dir_hints"], state["project_prefs"]
            paths = _binding_paths(state).get(scope, ())
            touched = paths if remove or unbind_all else (old_path, path)
            if any(p and state["binding_revisions"].get(p) != snapshot["binding_revisions"].get(p)
                   for p in touched):
                return False
            if remove or unbind_all or created_at:
                if (paths != snapshot["paths_by_scope"].get(scope, ())
                        or tuple(hints.get(scope, ())) != snapshot["dir_hints"].get(scope, ())
                        or any(mapping.get(p) != snapshot["path_to_scope"].get(p) for p in paths)):
                    return False
            if (remove or created_at) and prefs.get(scope) != snapshot["project_prefs"].get(scope):
                return False
            if old_path and (old_path not in paths or mapping.get(old_path) not in (None, scope)
                             or mapping.get(old_path) != snapshot["path_to_scope"].get(old_path)):
                return False
            if path:
                if (mapping.get(path) not in (None, scope) or validate_project_path(path) != path
                        or binding_context(path, mapping, paths=self.paths) != context):
                    return False
            drop = paths if remove or unbind_all else ([old_path] if old_path else [])
            for p in drop:
                if mapping.get(p) == scope:
                    del mapping[p]
            if drop:
                remaining = [p for p in hints.get(scope, []) if p not in drop]
                if remaining:
                    hints[scope] = remaining
                else:
                    hints.pop(scope, None)
            # 缺键为旧项目或已解绑。仅显式新建的无目录项目保留首次绑定资格。
            primary = state["primary_workspace"]
            if created_at:
                primary[scope] = path
            elif remove or unbind_all or old_path and primary.get(scope) == old_path and not path:
                primary.pop(scope, None)
            elif path and scope in primary and primary[scope] == old_path:
                primary[scope] = path
            if remove:
                prefs.pop(scope, None)
                # 创建可能只提交了 DB，移出时也推进水位，防止同刻重建复用其凭证。
                state["_project_clock"] = project_stamp(state)
            if created_at:
                prefs[scope] = _preference()
                state["_project_clock"] = max(created_at, state.get("_project_clock", ""))
            if path:
                mapping[path] = scope
                if path not in hints.setdefault(scope, []):
                    hints[scope].append(path)
                pref = prefs.setdefault(scope, _preference())
                if not pref["origin_dir_name"]:
                    pref["origin_dir_name"] = Path(old_path or path).name

        return self.edit_projects(edit)

    def record_scope_binding(self, workspace_path, scope, *, expected=None):
        path = normalize_workspace_path(workspace_path)
        scope = line(scope, "scope")
        if not path or is_reserved_scope(scope):
            return self.read_readonly()

        def bind(state):
            mapping, hints = state["path_to_scope"], state["dir_hints"]
            old = mapping.get(path)
            if expected is not None:
                prior, config, revision = expected
                if (state["binding_revisions"].get(path) != revision or old not in (prior, scope)
                        or find_memhub_config(path, paths=self.paths)[0] not in (config, scope)):
                    return False
            if old and old != scope and old in hints:
                hints[old] = [p for p in hints[old] if p != path]
                if not hints[old]:
                    del hints[old]
            mapping[path] = scope
            if path not in hints.setdefault(scope, []):
                hints[scope].append(path)

        return self._update({}, bind) or self.read_readonly()

    def remap_scope(self, source_scope, target_scope):
        source = line(source_scope, "source_scope")
        target = line(target_scope, "target_scope")
        if is_reserved_scope(source) or source == target:
            return self.read_readonly()

        def remap(state):
            mapping, hints = state["path_to_scope"], state["dir_hints"]
            state["project_prefs"].pop(source, None)
            state["primary_workspace"].pop(source, None)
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

    def rotate_device(self, expected_id, new_id):
        if not is_uuid4(expected_id) or not is_uuid4(new_id) or new_id == expected_id:
            invalid("重新登记需要新的设备标识")
        return self._update(dict(device_id=new_id, last_push=None, last_auto_push_at=None,
                                 last_auto_skip_reason=None), expected_device=expected_id)

    def edit_catalog_sources(self, edit):
        return self._update({}, field="catalog_sources", transform=edit)["catalog_sources"]

    def edit_web_briefs(self, edit):
        return self._update({}, field="web_briefs", transform=edit)["web_briefs"]

    def edit_host_roots(self, edit):
        return self._update({}, field="host_roots", transform=edit)["host_roots"]

    def edit_host_only_overrides(self, edit):
        return self._update({}, field="host_only_overrides", transform=edit)["host_only_overrides"]

    def _update(self, changes, edit=None, *, field=None, transform=None, expected_device=None):
        data_path(self.path.parent).mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock):
            saved = self._load()
            if expected_device is not None and saved.get("device_id") != expected_device:
                raise HubError("VERSION_CONFLICT", "设备身份已改变，请重新核对")
            state = _defaults() | saved | changes
            if not saved:
                state["device_id"] = str(uuid.uuid4())
            if edit:
                # 项目回调只能修改本机项目字段，无法替换设备身份或同步水位。
                keys = ("path_to_scope", "primary_workspace", "dir_hints", "project_prefs",
                        "scan_roots", "ignored_dirs", "_project_clock")
                projects = deepcopy({k: state[k] for k in keys if k in state})
                projects["binding_revisions"] = MappingProxyType(saved.get("binding_revisions", {}))
                if edit(projects) is False:
                    return None
                state.update({k: projects[k] for k in keys if k in projects})
            if transform is not None:
                state[field] = transform(state[field].copy())
            self._validate_prompts(state)
            _validate_projects(state)
            for scope, path in list(state["primary_workspace"].items()):
                if path and state["path_to_scope"].get(path) != scope:
                    del state["primary_workspace"][scope]
            if not _valid_sources(state["catalog_sources"]):
                invalid("目录来源格式无效")
            # 与映射同一次原子替换。解绑后重新绑定同名项目仍是一份新授权范围。
            revisions = dict(saved.get("binding_revisions", {}))
            current = state["path_to_scope"]
            previous = saved.get("path_to_scope", {})
            history = dict(saved.get("binding_history", {}))
            for path, scope in previous.items():
                if path not in history and current.get(path) != scope:
                    # 老状态仅保留最后一次映射，不能倒填该次绑定的生效日期。
                    history[path] = [dict(scope=scope, revision=revisions.get(path), effective_at=None)]
                if path not in current:
                    revisions.pop(path, None)
            for path, scope in current.items():
                if (path not in revisions or previous.get(path) != scope or
                        saved.get("project_prefs", {}).get(scope, {}).get("archived_at") !=
                        state["project_prefs"].get(scope, {}).get("archived_at")):
                    revision = str(uuid.uuid4())
                    if previous.get(path) == scope:
                        # 原地归档/恢复同步续接仍有效的授权。解绑再绑同名项目不能续接。
                        state["catalog_sources"] = [
                            dict(s, binding_revision=revision)
                            if s.get("binding_path") == path and s["scope"] == scope
                            and s["binding_revision"] == revisions.get(path) else s
                            for s in state["catalog_sources"]]
                    revisions[path] = revision
                    events = history.setdefault(path, [])
                    stamp = project_stamp({"_project_clock": events[-1]["effective_at"] if events else None})
                    events.append(dict(scope=scope, revision=revisions[path], effective_at=stamp))
            if history:
                state["binding_history"] = history
            if revisions or "binding_revisions" in saved:
                state["binding_revisions"] = revisions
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
