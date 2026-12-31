"""工作区只用调用方提供的真实绝对路径。解析与持久化分离。"""
import json
import os
from pathlib import Path
import stat

from .models import HubError, invalid, line


def is_reserved_scope(scope):
    return scope == "global" or scope.startswith("domain:")


def _strip_prefix(path):
    if os.name == "nt":
        path = path.replace("/", "\\")
        if path[:8].upper() == "\\\\?\\UNC\\":
            return "\\\\" + path[8:]
        return path.removeprefix("\\\\?\\")
    return path


def _plain(path, mode):
    info = path.lstat()
    return (mode(info.st_mode) and not path.is_symlink() and not os.path.isjunction(path)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def display_workspace_path(path):
    """仅用于按需展示。离线、重解析点或目标发生变化时保留原路径。"""
    try:
        directory = Path(_strip_prefix(os.fspath(path)))
        if directory.is_absolute() and _plain(directory, stat.S_ISDIR):
            real = _strip_prefix(os.path.realpath(directory, strict=True))
            if os.path.normcase(real) == os.path.normcase(directory):
                return real
    except (OSError, TypeError, ValueError):
        pass
    return path


def normalize_workspace_path(raw_path, *, paths=None):
    if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
        return None
    try:
        path = Path(_strip_prefix(raw_path))
        if paths is not None and paths.isolated:
            paths.external(path)
        if not path.is_absolute() or str(path).startswith("\\\\.\\"):
            return None
        # 先逐级核验原路径，不能让 normpath 折叠掉 link/..。
        for part in (*reversed(path.parents), path):
            if not _plain(part, stat.S_ISDIR):
                return None
        normalized = os.path.normcase(os.path.normpath(path))
        real = _strip_prefix(os.path.realpath(path, strict=True))
        if normalized == os.path.normcase(os.path.normpath(real)):
            return normalized
    except (OSError, ValueError, HubError):
        pass
    return None


def project_path_key(raw_path):
    """只做词法检查，已保存的失联路径不能要求磁盘在线。"""
    if isinstance(raw_path, str) and "\0" not in raw_path:
        path = Path(_strip_prefix(raw_path))
        if path.is_absolute() and path.name and ".." not in path.parts and not str(path).startswith("\\\\.\\"):
            return os.path.normcase(os.path.normpath(path))
    invalid("项目路径须为绝对目录，不能是根目录或含 .. 分量")


def validate_project_path(raw_path, *, paths=None):
    project_path_key(raw_path)
    path = normalize_workspace_path(raw_path, paths=paths)
    if not path:
        invalid("项目路径须为已存在且不经过链接或重解析点的普通目录")
    return path


def _ancestors(workspace_dir, max_up=5, paths=None):
    path = Path(workspace_dir)
    ceiling = paths.ceiling(path) if paths else None
    if ceiling and not path.is_relative_to(ceiling):
        return
    for _ in range(max_up + 1):
        try:
            if not _plain(path, stat.S_ISDIR):
                break
            yield path
            if path == path.parent or path == ceiling:
                break
            try:
                (path / ".git").lstat()
            except FileNotFoundError:
                path = path.parent
            else:
                break
        except OSError:
            break


def _config(directories):
    for directory in directories:
        path = directory / ".memhub.json"
        try:
            if _plain(path, stat.S_ISREG):
                before = path.lstat()
                if before.st_nlink > 1:
                    continue
                with path.open("r", encoding="utf-8-sig") as stream:
                    info = os.fstat(stream.fileno())
                    if info.st_nlink > 1 or info.st_nlink != before.st_nlink or not os.path.samestat(before, info):
                        continue
                    data = json.load(stream)
                if isinstance(data, dict):
                    scope = line(data.get("scope"), "scope")
                    scope.encode("utf-8")  # 排除 JSON 转义中的孤立代理码点。
                    return scope, str(directory)
        except (HubError, OSError, ValueError, RecursionError):
            continue
    return None, None


def find_memhub_config(workspace_dir, *, max_up=5, paths=None):
    path = normalize_workspace_path(workspace_dir, paths=paths)
    return _config(_ancestors(path, max_up, paths)) if path else (None, None)


def binding_context(workspace, mapping, *, paths=None):
    directories = list(_ancestors(workspace, paths=paths)) if workspace else []
    config_scope, _ = _config(directories)
    local_scope = next((line(mapping[str(d)], "scope") for d in directories if str(d) in mapping), None)
    return config_scope, local_scope


def resolve_scope(conn, local_state_data, *, explicit_scope, workspace_path, binding_check=False, paths=None):
    from .cloud import _aliases

    explicit = line(explicit_scope, "scope") if explicit_scope is not None else None
    workspace = normalize_workspace_path(workspace_path, paths=paths)
    result = dict(scope=explicit, source="explicit" if explicit else "none",
                  canonical_from=None, workspace_dir=workspace, alignment=None, should_persist=False)
    if explicit and is_reserved_scope(explicit):
        return result

    aliases = _aliases(conn)

    def canonical(name):
        return name if is_reserved_scope(name) else aliases.get(name, name)

    mapping = local_state_data.get("path_to_scope", {})
    config_scope, local_scope = binding_context(workspace, mapping, paths=paths)
    result["binding_basis"] = (mapping.get(workspace), config_scope,
                               local_state_data.get("binding_revisions", {}).get(workspace))
    if binding_check:
        result["binding_context"] = (config_scope, local_scope)

    original = explicit or config_scope or local_scope
    if not original:
        return result
    scope = canonical(original)
    result.update(scope=scope, canonical_from=original if scope != original else None)
    if not explicit:
        result["source"] = ".memhub.json" if config_scope else "path_to_scope"
        result["should_persist"] = (config_scope is not None and not is_reserved_scope(scope)
                                    and (not local_scope or canonical(local_scope) == scope))
        return result

    for source, suggested in ((".memhub.json", config_scope), ("path_to_scope", local_scope)):
        if suggested and canonical(suggested) != scope:
            result["alignment"] = dict(status="conflict", used_scope=scope, suggested_scope=canonical(suggested),
                                       source=source, workspace_path=workspace,
                                       hint="已采用显式作用域，请核对工作区绑定。")
            return result
    result["should_persist"] = bool(config_scope or local_scope) and not is_reserved_scope(scope)
    return result
