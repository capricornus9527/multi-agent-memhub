"""工作区只用调用方提供的真实绝对路径。解析与持久化分离。"""
import json
import os
from pathlib import Path
import stat

from .models import HubError, line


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


def normalize_workspace_path(raw_path):
    if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
        return None
    try:
        path = Path(_strip_prefix(raw_path))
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
    except (OSError, ValueError):
        pass
    return None


def _ancestors(workspace_dir, max_up=5):
    path = Path(workspace_dir)
    for _ in range(max_up + 1):
        try:
            if not _plain(path, stat.S_ISDIR):
                break
            yield path
            if path == path.parent:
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
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    scope = line(data.get("scope"), "scope")
                    scope.encode("utf-8")  # 排除 JSON 转义中的孤立代理码点。
                    return scope, str(directory)
        except (HubError, OSError, ValueError, RecursionError):
            continue
    return None, None


def find_memhub_config(workspace_dir, *, max_up=5):
    path = normalize_workspace_path(workspace_dir)
    return _config(_ancestors(path, max_up)) if path else (None, None)


def resolve_scope(conn, local_state_data, *, explicit_scope, workspace_path):
    from .cloud import _aliases

    explicit = line(explicit_scope, "scope") if explicit_scope is not None else None
    workspace = normalize_workspace_path(workspace_path)
    result = dict(scope=explicit, source="explicit" if explicit else "none",
                  canonical_from=None, workspace_dir=workspace, alignment=None, should_persist=False)
    if explicit and is_reserved_scope(explicit):
        return result

    aliases = _aliases(conn)

    def canonical(name):
        return name if is_reserved_scope(name) else aliases.get(name, name)

    directories = list(_ancestors(workspace)) if workspace else []
    config_scope, _ = _config(directories)
    mapping = local_state_data.get("path_to_scope", {})
    result["binding_basis"] = (mapping.get(workspace), config_scope)
    local_scope = next((line(mapping[str(d)], "scope") for d in directories if str(d) in mapping), None)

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
