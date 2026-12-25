"""多宿主规则与 Skill 的只读清点、对齐判定及本机共同祖先。"""
from contextlib import contextmanager, ExitStack, suppress
from dataclasses import dataclass
import difflib
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from types import MappingProxyType
import uuid
import _winapi

from .catalog import external_source, open_file, plain_directory, plain_file, verified_info
from .config import checked_path, data_path, protected_storage, runtime, test_host
from .db import file_lock
from .local_state import LocalState, unique_keys
from .models import HubError, compact, invalid, line, now


@dataclass(frozen=True)
class HostLayout:
    host_id: str
    rules_file: str | None
    extra_host_rules_glob: str | None
    skills_dir: str | None


HOST_LAYOUTS = MappingProxyType({
    "antigravity": HostLayout("antigravity", "AGENTS.md", "rules/*.md", "skills"),
    "codex": HostLayout("codex", "AGENTS.md", None, "skills"),
    "dsh": HostLayout("dsh", "AGENTS.md", None, None),
    "workbuddy": HostLayout("workbuddy", "rules/global-memobridge.md", None, "skills"),
})
HOST_ID_PATTERN = r"[a-z0-9][a-z0-9_-]{0,47}"
NORMALIZATION_VERSION = 1
BASELINE_SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1_048_576
GLOBAL_RULES_CHAR_WARN_THRESHOLD = 12_000
SHARED_RULE_PLACEMENT_NOTE = "新增共享规则须插在 `## 宿主专属` 之上"


def validate_host_id(host_id):
    if (not isinstance(host_id, str) or not re.fullmatch(HOST_ID_PATTERN, host_id)
            or host_id == "baseline" or PureWindowsPath(host_id).is_reserved()):
        invalid("宿主标识格式错误或使用了保留名")
    return host_id


def resolve_host_layout(host_id, *, layouts=HOST_LAYOUTS):
    validate_host_id(host_id)
    if host_id not in layouts:
        return HostLayout(host_id, "AGENTS.md", None, "skills")
    layout = layouts[host_id]
    if not isinstance(layout, HostLayout) or layout.host_id != host_id:
        invalid("宿主布局与宿主标识不匹配")
    return layout


def _single_line(value, name):
    text = line(value, name, 32767)
    if text != value or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", value):
        invalid(f"{name} 不能含首尾空白、控制符或无效字符")
    return text


def normalize_override_asset_id(asset_id):
    asset_id = _single_line(asset_id, "asset_id").casefold()
    if asset_id == "global_rules":
        return asset_id
    prefix, _, name = asset_id.partition("/")
    if (prefix != "skills" or not name or name != name.strip() or name.startswith(".")
            or ".." in name or "/" in name or "\\" in name or ":" in name):
        invalid("资产标识须为 global_rules 或 skills/<name>")
    return asset_id


def validate_host_roots_shape(value, *, layouts=None):
    if not isinstance(value, dict):
        invalid("host_roots 必须为对象")
    roots = {}
    for host, path in value.items():
        if layouts is not None and host in layouts:
            resolve_host_layout(host, layouts=layouts)
        else:
            validate_host_id(host)
        roots[host] = _single_line(path, "宿主目录")
    return roots


def validate_overrides_shape(value):
    if not isinstance(value, list):
        invalid("host_only_overrides 必须为列表")
    return list(dict.fromkeys(normalize_override_asset_id(item) for item in value))


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_HOST_SECTION = re.compile(r"##[ \t]+宿主专属[ \t]*")
_HEADING = re.compile(r"#{1,2}(?:[ \t]+.*)?")


def _frontmatter_length(lines):
    if not lines or lines[0].rstrip() != "---":
        return 0
    offset = len(lines[0])
    for index in range(1, len(lines)):
        raw = lines[index]
        body = raw.rstrip()
        offset += len(raw)
        if body in ("---", "..."):
            return offset
        if (_FENCE.match(body) or re.match(r"^[ \t]*#{2,}(?:[ \t]|$)", body)
                or body and not re.match(r"^(?:[ \t#]|- |[\w.-]+:)", body)):
            return 0
    return 0


def split_markdown_sections(text, *, allow_frontmatter=False):
    text = text.removeprefix("\ufeff")
    lines = text.splitlines(keepends=True)
    prefix = _frontmatter_length(lines) if allow_frontmatter else 0
    start = end = None
    offset = 0
    fence = None
    hits = 0
    for raw in lines:
        if offset < prefix:
            offset += len(raw)
            continue
        body = raw.rstrip("\r\n")
        marker = _FENCE.fullmatch(body)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        elif _HOST_SECTION.fullmatch(body):
            hits += 1
            start = offset
        elif start is not None and end is None and _HEADING.fullmatch(body):
            end = offset
        offset += len(raw)
    if fence or hits > 1:
        reason = "unclosed_code_fence" if fence else "duplicate_host_section"
        return dict(status="unclassified", shared=None, host_only=None, warnings=[reason])
    if start is None:
        return dict(status="classified", shared=text, host_only="", warnings=["missing_host_section"])
    return dict(status="classified", shared=text[:start] + (text[end:] if end is not None else ""),
                host_only=text[start:end], warnings=["content_after_host_section"] if end is not None else [])


def managed_ranges(text):
    """只写显式托管区。保留旧文件的只读清点语义。"""
    if split_markdown_sections(text)["status"] != "classified":
        invalid("重复宿主专属分段或代码围栏未闭合")
    ranges = {}
    offset = 0
    fence = opened = None
    private = False
    for raw in text.splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        marker = _FENCE.fullmatch(body)
        if re.search(r"MEMOBRIDGE\s*:", body, re.I):
            match = re.fullmatch(r"<!-- MEMOBRIDGE:(SHARED|L0):(START|END) -->", body)
            if not match or fence or private:
                invalid("托管边界损坏或位于非共享区域")
            key, kind = match.groups()
            if kind == "START":
                if key in ranges or opened:
                    invalid("重复或嵌套的托管标记")
                opened = (key, offset + len(raw))
            else:
                if not opened or opened[0] != key:
                    invalid("托管标记不匹配")
                ranges[key.lower()] = (opened[1], offset)
                opened = None
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        elif _HOST_SECTION.fullmatch(body):
            private = True
        offset += len(raw)
    if opened:
        invalid("托管区未闭合")
    return ranges


def normalize_shared_text(text):
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(row.rstrip() for row in text.split("\n")).strip("\n")


def is_reparse_or_link(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return bool(stat.S_ISLNK(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or os.path.isjunction(path))


def resolve_host_root_dir(raw_path, *, hub_root, detect_offline=False):
    raw = str(raw_path) if isinstance(raw_path, Path) else raw_path
    paths = runtime(hub_root)
    if detect_offline and not paths.isolated and test_host() is not None:
        invalid("隔离模式必须指定模拟宿主")
    path = external_source(paths, _single_line(raw, "宿主目录"))
    for protected in protected_storage(paths):
        checked_path(protected)
    if detect_offline:
        checked_path(path).lstat()
    return plain_directory(path)


def _local_dir(root, *parts):
    """逐级检查本机专用目录，不能先 resolve 跟随重解析点再校验。"""
    path = data_path(runtime(root).user_root, "data", *parts)
    if path.exists() and not path.is_dir():
        invalid("治理目录必须是普通目录")
    return path


@contextmanager
def _pinned_dir(root, *parts, create=True):
    """写入前逐级固定目录，不共享删除权限，防止校验后被重命名换成 Junction。"""
    user = checked_path(runtime(root).user_root)
    path = user.parent
    # 仅 FILE_READ_ATTRIBUTES 不会触发 Windows 共享检查。
    list_directory, share_read_write = 1, 0x1 | 0x2
    backup_semantics, open_reparse = 0x02000000, 0x00200000
    with ExitStack() as pins:
        for name in (user.name, "data", *parts):
            path /= name
            if create and not path.exists():
                path.mkdir(parents=path == user, exist_ok=True)
            handle = _winapi.CreateFile(str(path), list_directory, share_read_write, 0, _winapi.OPEN_EXISTING,
                                        backup_semantics | open_reparse, 0)
            pins.callback(_winapi.CloseHandle, handle)
            plain_directory(path)
        yield path


def _local_state(root, layouts):
    data = _local_dir(root)
    if data.exists():
        for path in (data / "local_state.json", data / "local_state.lock"):
            if path.exists() or is_reparse_or_link(path):
                plain_file(path)
    return LocalState(data.parent, layouts=layouts)


def get_prompt_roots(root, *, layouts=HOST_LAYOUTS):
    state = _local_state(root, layouts).read_readonly()
    return {key: state[key] for key in ("host_roots", "host_only_overrides")}


@contextmanager
def host_rules_lock(root):
    with _pinned_dir(root, "rules") as directory, file_lock(data_path(directory, "sync.lock")):
        yield directory


_ANY_ROOT = object()


def _change_host_root(root, host, path, expected_path, layouts):
    from .coordination import read_state, save_state

    with host_rules_lock(root), _pinned_dir(root, "steward") as steward:
        with file_lock(data_path(steward, "groups.lock")):
            def change(roots):
                previous = roots.get(host)
                if expected_path is not _ANY_ROOT and expected_path != previous:
                    raise HubError("VERSION_CONFLICT", "宿主目录已在另一窗口修改，请重新核对")
                target = None if path is None else str(resolve_host_root_dir(path, hub_root=root))
                if previous == target:
                    return roots
                settings = data_path(steward, "groups.json")
                saved = read_state(settings) or {}
                live = saved.get("builtin", {}).get("live_brief_sync", {})
                if host in live.get("hosts", []):
                    live["hosts"] = [item for item in live["hosts"] if item != host]
                # 先撤权并推进修订，再发布新目录。换回同一路径也需要重新确认。
                saved["host_roots_revision"] = uuid.uuid4().hex
                save_state(settings, saved)
                if target is None:
                    return {key: value for key, value in roots.items() if key != host}
                return roots | {host: target}

            state = _local_state(root, layouts)
            return dict(host_roots=state.edit_host_roots(change))


def set_host_root(root, host_id, path, *, layouts=HOST_LAYOUTS, expected_path=_ANY_ROOT):
    host = resolve_host_layout(host_id, layouts=layouts).host_id
    if path is None:
        invalid("请提供宿主目录")
    return _change_host_root(root, host, path, expected_path, layouts)


def remove_host_root(root, host_id, *, layouts=HOST_LAYOUTS, expected_path=_ANY_ROOT):
    return _change_host_root(root, validate_host_id(host_id), None, expected_path, layouts)


def update_host_only_override(root, asset_id, *, action):
    asset_id = normalize_override_asset_id(asset_id)
    if action not in ("add", "remove"):
        invalid("action 必须为 add 或 remove")

    def edit(ids):
        return ids + [asset_id] if action == "add" else [key for key in ids if key != asset_id]

    with _pinned_dir(root):
        return dict(host_only_overrides=_local_state(root, HOST_LAYOUTS).edit_host_only_overrides(edit))


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def skill_digest(file_hashes):
    return _sha(compact(sorted(file_hashes.items())))


def _read_bytes(path, info, limit=None):
    with open_file(path) as stream:
        actual = verified_info(stream, info)
        if limit is not None and actual.st_size > limit:
            invalid("文件已超出体积限制")
        return stream.read() if limit is None else stream.read(limit)


def _aux_text(text):
    rows = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(row.rstrip() for row in rows)


def _parse_file(raw, markdown, *, allow_frontmatter=False):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        if markdown:
            return dict(status="unclassified", warnings=["invalid_utf8"], shared=None)
        return dict(sha256=hashlib.sha256(raw).hexdigest())
    if not markdown:
        return dict(sha256=_sha(_aux_text(text)))
    parsed = split_markdown_sections(text, allow_frontmatter=allow_frontmatter)
    if parsed["status"] == "unclassified":
        return dict(status="unclassified", warnings=parsed["warnings"], shared=None)
    shared = normalize_shared_text(parsed["shared"])
    return dict(status="present", shared=shared, chars=len(shared), sha256=_sha(shared),
                warnings=parsed["warnings"])


def _ignored(name):
    name = name.casefold()
    return name.startswith(".") or name == "__pycache__" or name.endswith((".key", ".pyc"))


class _HostScan:
    def __init__(self, directory, layout, excluded, cache):
        self.base = directory
        self.layout = layout
        self.host = layout.host_id
        self.excluded = excluded
        self.cache = cache

    def exclude(self, path, reason):
        self.excluded.append(dict(host=self.host, path=path.relative_to(self.base).as_posix(), reason=reason))

    def children(self, directory):
        if is_reparse_or_link(directory):
            self.exclude(directory, "reparse_point")
            return
        if not directory.exists():
            return
        for path in sorted(plain_directory(directory).iterdir(), key=lambda f: f.name.casefold()):
            if _ignored(path.name):
                self.exclude(path, "excluded_name")
            else:
                yield path

    def file(self, path, *, markdown=False, allow_frontmatter=False, capture_source=False):
        if is_reparse_or_link(path):
            self.exclude(path, "reparse_point")
            return None
        if not path.is_file():
            return None
        if path.lstat().st_nlink != 1:
            self.exclude(path, "hardlink")
            return None
        info = plain_file(path)
        if info.st_size > MAX_FILE_BYTES:
            self.exclude(path, "too_large")
            return None
        # 仅在 MCP 进程中缓存；即使命中，也先核对本次目录、链接和文件类型。
        key = self.host, str(path)
        stamp = info.st_size, info.st_mtime_ns
        cached = self.cache.get(key) if self.cache is not None else None
        if cached and cached[:2] == stamp:
            return cached[2]
        raw = _read_bytes(path, info, MAX_FILE_BYTES)
        parsed = _parse_file(raw, markdown, allow_frontmatter=allow_frontmatter)
        if capture_source:
            # 工单复核需对照原始文件，治理摘要只覆盖共享段或整个 Skill 目录。
            parsed["raw_sha256"] = hashlib.sha256(raw).hexdigest()
        if self.cache is not None:
            self.cache[key] = (*stamp, parsed)
        return parsed

    def skill(self, directory, asset_id, aux_paths):
        main = None
        main_excluded = False
        hashes = {}
        todo = [directory]
        while todo:
            for path in self.children(todo.pop()):
                key = path.relative_to(directory).as_posix().casefold()
                if is_reparse_or_link(path):
                    self.exclude(path, "reparse_point")
                    if key == "skill.md":
                        main_excluded = True
                    continue
                if key == "skill.md":
                    main = result = self.file(path, markdown=True, allow_frontmatter=True,
                                              capture_source=aux_paths is not None)
                    main_excluded = result is None
                elif path.is_dir():
                    todo.append(path)
                    continue
                else:
                    result = self.file(path)
                if result is None:
                    continue
                if key in hashes:
                    invalid("Skill 文件路径大小写折叠后重名")
                if "sha256" in result:
                    hashes[key] = result["sha256"]
                    if aux_paths is not None and key != "skill.md":
                        aux_paths[asset_id, self.host, key] = path
        if main is None:
            main = (dict(status="unclassified", warnings=["skill_md_excluded"]) if main_excluded
                    else dict(status="missing", warnings=["missing_skill_md"]))
        item = dict(main, file_hashes=hashes, has_main="skill.md" in hashes, main_excluded=main_excluded)
        if item["has_main"]:
            item["sha256"] = skill_digest(hashes)
        return item

    def scan(self, threshold, aux_paths):
        assets = {}
        if self.layout.rules_file is None:
            return assets
        rules = self.file(self.base / self.layout.rules_file, markdown=True, capture_source=aux_paths is not None)
        if rules:
            if rules.get("chars", 0) > threshold:
                rules = dict(rules, warnings=rules["warnings"] + ["global_rules_char_limit_exceeded"])
            assets["global_rules"] = rules
        extra = self.layout.extra_host_rules_glob
        if extra:
            pattern = Path(extra)
            for path in self.children(self.base / pattern.parent):
                if path.match(pattern.name):
                    result = self.file(path)
                    if result:
                        rel = path.relative_to(self.base).as_posix()
                        assets[f"host_rules/{self.host}/{rel}"] = dict(result, status="present", warnings=[])
        if self.layout.skills_dir is None:
            return assets
        for path in self.children(self.base / self.layout.skills_dir):
            try:
                asset_id = normalize_override_asset_id(f"skills/{path.name}")
            except HubError:
                self.exclude(path, "invalid_asset_name")
                continue
            if asset_id in assets:
                invalid("Skill 名称大小写折叠后重名")
            if is_reparse_or_link(path):
                if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                    assets[asset_id] = dict(status="linked", warnings=[])
                else:
                    self.exclude(path, "reparse_point")
            elif path.is_dir():
                assets[asset_id] = self.skill(path, asset_id, aux_paths)
        return assets


def _atomic_text(path, text):
    temp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _ancestor_file(asset_id, digest):
    # 新旧版本使用不同文件名，baseline.json 是唯一发布点。
    return f"ancestors/asset-{_sha(asset_id)[:24]}-{digest}.txt"


def _read_local(path):
    return _read_bytes(path, plain_file(path)).decode("utf-8")


def parse_baseline(raw):
    """只验证基线内容，允许离线核对尚不能作为运行根的旧安装。"""
    try:
        data = json.loads(raw, object_pairs_hook=unique_keys)
        if (not isinstance(data, dict) or data.get("schema_version") != BASELINE_SCHEMA_VERSION
                or data.get("normalization") != NORMALIZATION_VERSION
                or not isinstance(data.get("assets"), dict)):
            raise ValueError
        for key, item in data["assets"].items():
            hosts = item["aligned_hosts"]
            digest = item["aligned_sha256"]
            if (not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) for h in hosts)
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                    or item["ancestor_file"] != _ancestor_file(key, digest)):
                raise ValueError
        return data
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise HubError("INVALID_STATE", "本机治理基线无效，已保留原文件") from exc


class GovernanceBaseline:
    def __init__(self, root, *, layouts=HOST_LAYOUTS):
        self.runtime = runtime(root)
        self.layouts = layouts
        self.directory = data_path(self.runtime.user_root, "data", "governance")
        self.path = self.directory / "baseline.json"
        self.lock = self.directory / "baseline.lock"

    def read_readonly(self):
        directory = _local_dir(self.runtime, "governance")
        empty = dict(schema_version=BASELINE_SCHEMA_VERSION, normalization=NORMALIZATION_VERSION, assets={})
        if not directory.exists():
            return empty
        try:
            return parse_baseline(_read_local(self.path))
        except FileNotFoundError:
            return empty
        except UnicodeDecodeError as exc:
            raise HubError("INVALID_STATE", "本机治理基线无效，已保留原文件") from exc

    def read_ancestor(self, asset_id):
        entry = self.read_readonly()["assets"].get(asset_id)
        return self._ancestor(entry)

    def _ancestor(self, entry):
        if not entry:
            return None
        _local_dir(self.runtime, "governance", "ancestors")
        try:
            return _read_local(self.directory / entry["ancestor_file"])
        except FileNotFoundError:
            # 扫描后基线可能已换代，不能把新祖先混入旧判定。
            return None

    @contextmanager
    def _write_lock(self):
        with _pinned_dir(self.runtime, "governance", "ancestors"):
            if self.lock.exists() or is_reparse_or_link(self.lock):
                plain_file(self.lock)
            with file_lock(self.lock):
                yield

    def advance(self, updates, *, expected_roots, expected_overrides):
        """只接收已全员对齐的清点项。锁内复核配置和清点时所见的上次基线。"""
        if not updates:
            return []
        with self._write_lock():
            config = get_prompt_roots(self.runtime, layouts=self.layouts)
            if (config["host_roots"] != expected_roots
                    or config["host_only_overrides"] != expected_overrides):
                return []
            layouts = {host: resolve_host_layout(host, layouts=self.layouts) for host in config["host_roots"]}
            data = self.read_readonly()
            assets = data["assets"]
            advanced, new_files, old_files = [], {}, []
            for key, item in updates.items():
                hosts = _asset_hosts(key, layouts)
                previous = assets.get(key)
                if (len(hosts) < 2 or hosts != sorted(item["hosts"]) or item["status"] != "aligned"
                        or item["scope"] != "shared" or key in config["host_only_overrides"]
                        or previous != item["baseline"]):
                    continue
                first = item["hosts"][hosts[0]]
                digest = first.get("sha256")
                if (key.startswith("skills/") and any(not v.get("has_main") or v.get("main_excluded")
                                                     for v in item["hosts"].values())):
                    continue
                if (not digest or not re.fullmatch("[0-9a-f]{64}", digest)
                        or any(v["status"] != "present" or v.get("sha256") != digest
                               for v in item["hosts"].values())):
                    continue
                if previous and previous["aligned_sha256"] == digest and previous["aligned_hosts"] == hosts:
                    continue
                ref = _ancestor_file(key, digest)
                if previous is None or previous["ancestor_file"] != ref:
                    new_files[self.directory / ref] = first["shared"]
                    if previous:
                        old_files.append(self.directory / previous["ancestor_file"])
                assets[key] = dict(aligned_sha256=digest, aligned_hosts=hosts, aligned_at=now(),
                                   ancestor_file=ref)
                if "file_hashes" in first:
                    assets[key]["file_hashes"] = first["file_hashes"]
                advanced.append(key)
            if advanced:
                try:
                    for path, text in new_files.items():
                        _atomic_text(path, text)
                    _atomic_text(self.path, compact(data))
                except OSError:
                    for path in new_files:
                        path.unlink(missing_ok=True)
                    raise
                for path in old_files:
                    # 元数据已提交，读者持有旧祖先时允许延后清理。
                    with suppress(OSError):
                        path.unlink()
            return advanced

    def remove_asset(self, asset_id):
        if asset_id not in self.read_readonly()["assets"]:
            return False
        with self._write_lock():
            data = self.read_readonly()
            entry = data["assets"].pop(asset_id, None)
            if not entry:
                return False
            _atomic_text(self.path, compact(data))
            with suppress(OSError):
                (self.directory / entry["ancestor_file"]).unlink()
            return True


def unshare_asset(root, asset_id, *, add_override=False):
    asset_id = normalize_override_asset_id(asset_id)
    if add_override:
        update_host_only_override(root, asset_id, action="add")
    removed = GovernanceBaseline(root).remove_asset(asset_id)
    return dict(asset_id=asset_id, removed=removed, **get_prompt_roots(root))


def _classify(entries, baseline, shared, store):
    if any(v["status"] == "linked" for v in entries.values()):
        return dict(status="linked")
    if shared and len(entries) >= 2 and any(v["status"] == "host_unavailable" for v in entries.values()):
        return dict(status="host_unavailable")
    if any(v["status"] == "unclassified" for v in entries.values()):
        return dict(status="unclassified")
    if any(v.get("has_main") is False for v in entries.values()):
        # 只有曾共享入口且仍有有效副本时，缺入口才是可询问的删除。
        if (not baseline or not any(v.get("has_main") for v in entries.values())
                or ("skill.md" not in baseline.get("file_hashes", {}) and not store._ancestor(baseline))):
            return dict(status="unclassified")
    if not shared or len(entries) < 2:
        return dict(status="host_only" if not shared else "single_host")
    hashes = {host: entry.get("sha256") for host, entry in entries.items()}
    if None not in hashes.values() and len(set(hashes.values())) == 1:
        return dict(status="aligned")
    if not baseline:
        return dict(status="conflict", reason="uninitialized_conflict")
    base = baseline["aligned_sha256"]
    old = baseline["aligned_hosts"]
    changed = [host for host, digest in hashes.items() if digest != base]
    if old and all(hashes.get(host) == base for host in old):
        return dict(status="unilateral", reason="new_host_onboarding", source_host=old[0],
                    target_hosts=changed)
    if len(changed) == 1 and changed[0] in old:
        host = changed[0]
        if entries[host]["status"] == "missing" or not entries[host].get("shared"):
            return dict(status="unilateral", reason="single_host_delete", missing_host=host)
        return dict(status="unilateral", reason="single_host_edit", source_host=host,
                    target_hosts=[h for h in entries if h != host])
    return dict(status="conflict", reason="multi_host_conflict")


def _affected(item):
    return (item["scope"] == "shared"
            and (item["status"] not in ("aligned", "linked") or bool(item["warnings"])))


def _asset_hosts(key, layouts):
    return sorted(host for host, layout in layouts.items() if layout.rules_file is not None
                  and (not key.startswith("skills/") or layout.skills_dir is not None))


def evaluate_prompts(root, *, layouts=HOST_LAYOUTS, cache=None,
                     char_warn_threshold=GLOBAL_RULES_CHAR_WARN_THRESHOLD, _aux_paths=None):
    config = get_prompt_roots(root, layouts=layouts)
    roots = config["host_roots"]
    host_layouts = {host: resolve_host_layout(host, layouts=layouts) for host in roots}
    hosts = _asset_hosts("global_rules", host_layouts)
    assets, excluded, unavailable = {}, [], []
    report = dict(**config, assets=assets, excluded=excluded, unavailable_hosts=unavailable, drift_fp=None)
    if not hosts:
        return report
    store = GovernanceBaseline(root)
    baseline = store.read_readonly()["assets"]
    inventory = {}
    for host in hosts:
        try:
            directory = resolve_host_root_dir(roots[host], hub_root=root)
            scan = _HostScan(directory, host_layouts[host], excluded, cache)
            inventory[host] = scan.scan(char_warn_threshold, _aux_paths)
        except (OSError, HubError):
            unavailable.append(host)
            inventory[host] = {}

    keys = set(baseline).union(*inventory.values())
    fingerprint = []
    for key in sorted(keys):
        eligible = _asset_hosts(key, host_layouts)
        if not eligible:
            continue
        present = {h: items[key] for h, items in inventory.items() if key in items}
        previous = baseline.get(key)
        shared = (previous is not None or len(present) >= 2) and key not in config["host_only_overrides"]
        entries = {h: present.get(h, dict(status="host_unavailable" if h in unavailable else "missing"))
                   for h in eligible}
        warnings = sorted({w for entry in present.values() for w in entry["warnings"]})
        verdict = _classify(entries, previous, shared, store)
        item = dict(asset_id=key, scope="shared" if shared else "host_only", hosts=entries,
                    baseline=previous, warnings=warnings, **verdict)
        assets[key] = item
        if len(eligible) >= 2 and _affected(item):
            fingerprint.append((key, item["status"], tuple(warnings)))
    if fingerprint:
        report["drift_fp"] = _sha(compact(fingerprint))[:16]
    return report


def check_prompts(root, *, readonly=False, export=True, layouts=HOST_LAYOUTS,
                  char_warn_threshold=GLOBAL_RULES_CHAR_WARN_THRESHOLD):
    from .prompt_drift import cleanup_stale_seen, snapshot_seen

    seen = snapshot_seen(root, layouts=layouts) if not readonly else set()
    report = evaluate_prompts(root, layouts=layouts, char_warn_threshold=char_warn_threshold)
    report.update(advanced=[], cleaned_seen=0)
    if readonly or not report["host_roots"]:
        return report
    updates = {key: item for key, item in report["assets"].items() if item["status"] == "aligned"}
    report["advanced"] = GovernanceBaseline(root, layouts=layouts).advance(
        updates, expected_roots=report["host_roots"], expected_overrides=report["host_only_overrides"])
    report["cleaned_seen"] = cleanup_stale_seen(root, active_fp=report["drift_fp"], snapshot=seen, layouts=layouts)
    if export:
        from .portable import export_portable

        try:
            if _local_state(root, layouts).read_readonly().get("cloud_dir"):
                report["export"] = export_portable(root, layouts=layouts)
        except Exception as exc:
            # 本机检查和基线提交已经完成，冷备失败不改变治理结论。
            report["export"] = dict(exported=False, reason="error", error=str(exc))
            report["warnings"] = [f"独立冷备导出失败，已保留本机检查结果。{exc}"]
        if "export" in report:
            # 联合报告只列资产元数据，不能从治理区旁路带回跳过文件的原文。
            for item in report["assets"].values():
                for entry in item["hosts"].values():
                    entry.pop("shared", None)
    return report


def _advice(item):
    reason = item.get("reason")
    if reason == "new_host_onboarding":
        targets = "、".join(item["target_hosts"])
        return f"新宿主接入。建议从仍符合基线的 {item['source_host']} 同步到 {targets}，禁止反向覆盖老宿主。"
    if reason == "single_host_edit":
        return f"单边修改。建议以 {item['source_host']} 为参考源，同步到 {'、'.join(item['target_hosts'])}。"
    if reason == "single_host_delete":
        return f"{item['missing_host']} 缺少文件或共享区已清空。请确认恢复该端、同步删除或移出共享。"
    if item["status"] == "conflict":
        label = "未初始化分歧" if reason == "uninitialized_conflict" else "多端分歧"
        return f"{label}。请对照各端原文并指定基准端。"
    if item["status"] == "unclassified":
        if {"missing_skill_md", "skill_md_excluded"} & set(item["warnings"]):
            return "无法归类。请先核对缺失或被排除的 SKILL.md。"
        return "无法归类。请先修复未闭合围栏、重复分区标题或文本编码，再检查。"
    if item["status"] == "host_unavailable":
        return "宿主不可用。请先核对根目录及读取权限。"
    return "请核对结构和篇幅告警。"


def _diff(old, new, source, target):
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), source, target, lineterm=""))


def _block(text, language=""):
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}{language}\n{text}\n{fence}"


def _aux_diffs(item, paths):
    """无祖先时对照各端，不指定来源。只为不同的文件复读正文，复核后才展示。"""
    files = {host: entry.get("file_hashes", {}) for host, entry in item["hosts"].items()}
    result = {}
    for name in sorted(set().union(*files.values()) - {"skill.md"}):
        hashes = {host: entries.get(name) for host, entries in files.items()}
        if len(set(hashes.values())) == 1:
            continue
        texts, raw_hashes = {}, {}
        for host, digest in hashes.items():
            if digest is None:
                texts[host] = ""
                continue
            path = paths[item["asset_id"], host, name]
            try:
                raw = _read_bytes(path, plain_file(path), MAX_FILE_BYTES)
                text = _aux_text(raw.decode("utf-8"))
            except (OSError, HubError, UnicodeDecodeError):
                continue
            if _sha(text) == digest:
                texts[host] = text
                raw_hashes[host] = hashlib.sha256(raw).hexdigest()
        diffs = [_diff(texts[a], texts[b], f"{a}/{name}", f"{b}/{name}")
                 for a, b in combinations(texts, 2) if hashes[a] != hashes[b]]
        result[name] = dict(hashes=hashes, raw_hashes=raw_hashes, diffs=diffs)
    return result


def build_alignment_brief(root, *, asset_id=None, layouts=HOST_LAYOUTS):
    if asset_id is not None:
        asset_id = normalize_override_asset_id(asset_id)
    paths = {}
    report = evaluate_prompts(root, layouts=layouts, _aux_paths=paths)
    store = GovernanceBaseline(root)
    lines = ["# 提示词与 Skill 对齐工单", SHARED_RULE_PLACEMENT_NOTE, "请用户确认后再修改宿主文件。"]
    assets = {}
    for key, item in report["assets"].items():
        if (asset_id is not None and key != asset_id) or not _affected(item) or len(item["hosts"]) < 2:
            continue
        ancestor = store._ancestor(item["baseline"])
        advice = _advice(item)
        diffs = {}
        assets[key] = dict(item, advice=advice, ancestor=ancestor, diffs=diffs)
        lines.extend([f"## {key} · {item['status']}", advice])
        if item["warnings"]:
            lines.append("告警 " + "、".join(item["warnings"]))
        lines.append("### 共同祖先")
        if ancestor is not None:
            lines.append(_block(ancestor))
        else:
            lines.append("共同祖先已不可用，请重新检查。" if item["baseline"] else "尚无对齐基线。")
        old_files = (item["baseline"] or {}).get("file_hashes", {})
        if ancestor is None and key.startswith("skills/"):
            changes = _aux_diffs(item, paths)
            assets[key]["file_diffs"] = changes
            for entry in item["hosts"].values():
                entry.pop("file_hashes", None)
            for name, change in changes.items():
                lines.append(f"### 目录文件差异 {name}")
                lines.extend(f"- {host}  {digest or '缺失'}" for host, digest in change["hashes"].items())
                lines.extend(_block(diff, "diff") for diff in change["diffs"] if diff)
        for host, entry in item["hosts"].items():
            lines.append(f"### {host} · {entry['status']}")
            shared = entry.get("shared")
            if shared is not None:
                lines.append(_block(shared))
            if entry["status"] not in ("present", "missing"):
                continue
            diff = _diff(ancestor or "", shared or "", "ancestor" if ancestor is not None else "/dev/null", host)
            files = entry.get("file_hashes", {})
            changed = sorted(f for f in old_files.keys() | files.keys()
                             if f != "skill.md" and old_files.get(f) != files.get(f))
            if ancestor is not None and changed:
                lines.append("目录文件差异 " + "、".join(changed))
            diffs[host] = diff
            if diff:
                lines.append(_block(diff, "diff"))
    return dict(placement_note=SHARED_RULE_PLACEMENT_NOTE, assets=assets,
                brief_markdown="\n\n".join(lines))
